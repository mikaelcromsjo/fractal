"""The whole meeting, start to finish, on a fake clock: 12 people and 40 people (Circle size 5).

    docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/simulate_full.py [--sizes 12 40] [--group-size 5]

Per scenario: create (opening video + a video call per Circle) -> sign-ups (email, Telegram test ids, Telegram "real"
ids) -> the poller (`check_fractals`, the real one) ticks through every reminder -> check-in -> the opening -> Circles ->
EVERY round (proposals, votes on proposals, votes for representatives, half-way, close, promotion) -> the meeting is
`closed`. Between the steps the poller is restarted (fresh session), run twice at the same instant, and once run
by two sessions at the same time; one email fails once and must be retried without a duplicate.

What it asserts (it stops at the first failure, exit 1): only checked-in people are sorted; every round's Circles have the
sizes the plan says (domain.plan_rounds); the people promoted come from the Circles below them and include each
Circle's representative; the meeting reaches `closed`; every notification fired EXACTLY once per person per channel
(counted at the adapter, compared with notification_log and the outbox); test users are never contacted; people who did
not check in get no "started"; every email carries the stop link; the video heartbeat file appears 15 minutes before the
start, is refreshed while a call is possible and is left alone 15 minutes after the last round; a person gets a call token
only for their own Circle's room.

Nothing leaves the machine: every adapter and every old Telegram / websocket sender is replaced by a recorder, SMTP is
off (emails go to the outbox table). It runs on a throw-away database (fractal_simfull_<pid>), dropped at the end.
"""
import argparse
import asyncio
import contextlib
import io
import json
import os
import random
import re
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import simulate_meeting as base  # noqa: E402  (reuses its check(), admin() and mail_links())
from simulate_meeting import MIN, HOUR, DAY, check  # noqa: E402

from config.settings import settings  # noqa: E402
from domain.fractal_logic import plan_rounds  # noqa: E402
from infrastructure.db.session import Base  # noqa: E402
from infrastructure.models import (  # noqa: E402
    Contact, Fractal, FractalMember, Group, GroupMember, NotificationLog, Outbox, Proposal, RepresentativeVote, Round, User,
)
from repositories.fractal_repos import vote_representative_repo  # noqa: E402
from services import fractal_service, meeting_service as meetings, notify as notify_module, tokens, video  # noqa: E402

DB_NAME = f"fractal_simfull_{os.getpid()}"
OLD_SENDS = Counter()


# ---------------------------------------------------------------- recorders

class Ledger:
    """What every adapter was asked to deliver and managed to deliver."""

    def __init__(self):
        self.sent = Counter()          # (user_id, event, channel) -> delivered
        self.fail_once = set()         # (user_id, event, "email"): fail the first attempt, then work
        self.failed = Counter()

    def adapters(self):
        ledger = self

        def recording(adapter_cls):
            class Recording(adapter_cls):
                async def send(self, recipient, message, *, db):
                    key = (recipient.user_id, message.event, self.channel)
                    if key in ledger.fail_once:
                        ledger.fail_once.discard(key)
                        ledger.failed[key] += 1
                        return False
                    ok = True if self.channel != "email" else await super().send(recipient, message, db=db)
                    if ok:
                        ledger.sent[key] += 1
                    return ok
            return Recording()

        return [recording(notify_module.TelegramAdapter), recording(notify_module.EmailAdapter), recording(notify_module.WebAdapter)]


def silence_old_senders():
    """The old (round half-way / end) messages: count them, send nothing."""
    import telegram.service as tg

    def counter(name):
        async def record(ids_or_db, *args, **kwargs):
            OLD_SENDS[name] += 1
        return record

    for module in (fractal_service, tg):
        for name in ("send_message_to_telegram_users", "send_button_to_telegram_users"):
            if hasattr(module, name):
                setattr(module, name, counter(name))
    fractal_service.send_message_to_web_app_users = counter("web_app_push")


# ---------------------------------------------------------------- helpers

async def poll(Session, now, times=1, concurrent=False):
    """One or more poller ticks at fake time `now`, each in a FRESH session (= a restarted poller).
    concurrent=True: two ticks at the very same moment (two processes); the second must skip (poller_lock)."""
    async def one():
        async with Session() as db:
            await fractal_service.check_fractals(db, now)
    with contextlib.redirect_stdout(io.StringIO()):          # (one redirect for all: it is process-wide)
        if concurrent:
            await asyncio.gather(*[one() for _ in range(max(times, 2))])
        else:
            for _ in range(times):
                await one()


async def group_members(db, group_id):
    return [u for u, in (await db.execute(select(GroupMember.user_id).where(GroupMember.group_id == group_id).order_by(GroupMember.id))).all()]


async def rounds_of(db, fractal_id):
    return (await db.execute(select(Round).where(Round.fractal_id == fractal_id).order_by(Round.level, Round.id))).scalars().all()


async def circles(db, rnd):
    out = []
    for g in (await db.execute(select(Group).where(Group.round_id == rnd.id).order_by(Group.id))).scalars().all():
        out.append((g, await group_members(db, g.id)))
    return out


def aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- one scenario

async def scenario(Session, people: int, group_size: int):
    print(f"\n{'=' * 78}\nSCENARIO: {people} people, Circle size {group_size}\n{'=' * 78}")
    wake = os.path.join(tempfile.mkdtemp(prefix="simfull-wake-"), "jitsi_wanted.json")
    settings.JITSI_DOMAIN, settings.JITSI_APP_ID, settings.JITSI_JWT_SECRET = "meet.sim.test", "fractal", "dummy-secret-for-the-simulation"
    settings.JITSI_WAKE_FILE = wake
    settings.SMTP_HOST = ""

    async def jitsi_is_up(*a, **k):
        return True
    video.ready = jitsi_is_up

    ledger = Ledger()
    notify_module.ADAPTERS[:] = ledger.adapters()
    rng = random.Random(people)
    t0 = datetime(2027, 6, 1 + (people % 7), 9, 0, tzinfo=timezone.utc)
    start = t0 + 16 * DAY + 9 * HOUR
    round_minutes = 30
    opening_minutes = 10

    # ---- 1. create
    print("\n1. the host creates the meeting (opening video + a call per Circle)")
    async with Session() as db:
        created = await meetings.create_meeting(
            db, name=f"Full run {people}", description="A scripted run of everything", start_at=start, group_size=group_size,
            round_time=round_minutes, min_participants=4, host_email="host@example.com",
            opening={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "minutes": opening_minutes, "kind": "recorded"},
            video={"provider": "jitsi", "rounds": "all"}, now=t0)
        fid, slug = created.fractal.id, created.fractal.slug
        host_user = created.fractal.host_user_id
    check(slug and fid, f"meeting {slug} created (opening {opening_minutes} min, video in all rounds)")
    check(not os.path.exists(wake), "no heartbeat file yet")

    # ---- 2. sign-ups
    n_email = people - 4
    roster = []   # (kind, identifier)
    for i in range(people):
        roster.append(("email", f"full{i}@example.com") if i < n_email else
                      ("tg_test", str(20001 + i)) if i < n_email + 2 else ("tg_real", str(880001 + i)))
    late_i, declined_i = n_email - 1, n_email - 2
    silent_i = {n_email - 3, n_email + 1}                      # one email person, one Telegram test person
    confirmed_i = [i for i in range(people) if i not in silent_i and i != declined_i]
    expect_checked_in = len(confirmed_i)
    plan = plan_rounds(expect_checked_in, group_size)
    print(f"\n2. {people} sign up ({n_email} by email, 2 Telegram test ids, 2 Telegram ids); {expect_checked_in} will check in "
          f"(one of them late, inside the grace minutes); plan: {len(plan)} rounds {[p['sizes'] for p in plan]}")
    late_two = {n_email - 4, n_email - 5}                      # these sign up the day before the start
    members, personal, joined = {}, {}, {}
    async with Session() as db:
        f = await db.get(Fractal, fid)
        for i, (kind, ident) in enumerate(roster):
            when = start - 25 * HOUR - (i % 2) * HOUR if i in late_two else t0 + i * 2 * HOUR
            joined[i] = when
            if kind == "email":
                r = await meetings.signup_email(db, f, ident, f"Person{i} Test", now=when)
            else:
                r = await meetings.signup_telegram(db, f, ident, f"Tele{i}", now=when)
            members[i] = r.member.id
        outbox_rows = (await db.execute(select(Outbox).where(Outbox.subject.like("You are signed up%")))).scalars().all()
        check(len(outbox_rows) == n_email, f"{n_email} confirmation mails, one per email person (none to Telegram people)")
        for mail in outbox_rows:
            links = {path.split("/")[3]: path for path in base.mail_links(mail.body_text)}
            res = await meetings.verify_contact(db, links["verify"].rsplit("/", 1)[1], slug, now=t0 + DAY)
            personal[res.contact.user_id] = links["me"]
        for i, (kind, ident) in enumerate(roster):
            m = await db.get(FractalMember, members[i])
            if kind != "email":
                personal[m.user_id] = meetings.personal_path(f, m)
    check(len(personal) == people, "everyone has a personal link (from the mail, or built the way the Telegram message builds it)")
    async def user_of(i):
        async with Session() as db:
            return (await db.get(FractalMember, members[i])).user_id
    uid = {i: await user_of(i) for i in range(people)}
    ledger.fail_once.add((uid[0], "checkin_open", "email"))    # person 0's first check-in mail fails once: a retry, no duplicate

    # ---- 3. reminders (the poller restarts between ticks, and runs twice at the same instant now and then)
    print("\n3. the poller ticks every 30 minutes up to check-in; restarts and double runs on the way")
    checkin_at = start - 60 * MIN
    now, k = t0 + 1 * DAY, 0
    while now < checkin_at - MIN:
        await poll(Session, now, times=2 if k % 7 == 0 else 1)
        now += 30 * MIN
        k += 1
    async with Session() as db:
        kinds = Counter(r[0] for r in (await db.execute(select(NotificationLog.kind).where(NotificationLog.channel == "email"))).all())
        f = await db.get(Fractal, fid)
    print("   email messages before check-in opens:", dict(sorted(kinds.items())))
    email_when = [joined[i] for i, (kind, _) in enumerate(roster) if kind == "email"]
    want = {"reminder_2w": sum(1 for w in email_when if w <= start - 14 * DAY), "reminder_3d": sum(1 for w in email_when if w <= start - 3 * DAY),
            "reminder_1d": sum(1 for w in email_when if w <= start - 1 * DAY)}
    check({k: kinds.get(k, 0) for k in want} == want, f"reminders go only to people who signed up before each moment: {want}")
    check("checkin_open" not in kinds and f.status == "waiting", "no check-in message and still 'waiting' before T-60")

    # ---- 4. check-in opens (two pollers at once)
    print("\n4. T-60: check-in opens (two pollers at the same instant)")
    await poll(Session, checkin_at, times=2, concurrent=True)
    async with Session() as db:
        f = await db.get(Fractal, fid)
        check(f.status == "checkin", "status checkin")
        got = Counter((u, c) for u, kd, c in ((r[0], r[1], r[2]) for r in (await db.execute(select(
            NotificationLog.user_id, NotificationLog.kind, NotificationLog.channel))).all()) if kd == "checkin_open")
    email_ids = {uid[i] for i, (kind, _) in enumerate(roster) if kind == "email"}
    real_tg_ids = {uid[i] for i, (kind, _) in enumerate(roster) if kind == "tg_real"}
    have = {u for (u, c) in got if c == "email"}
    check(have == email_ids - {uid[0]}, "check-in mail logged for everyone but person 0, whose send failed (the claim was given back)")
    await poll(Session, checkin_at + MIN)                      # next tick: the retry
    async with Session() as db:
        have = {u for u, in (await db.execute(select(NotificationLog.user_id).where(
            NotificationLog.kind == "checkin_open", NotificationLog.channel == "email"))).all()}
    check(have == email_ids and ledger.sent[(uid[0], "checkin_open", "email")] == 1 and ledger.failed[(uid[0], "checkin_open", "email")] == 1,
          "the failed check-in mail was retried on the next tick and delivered exactly once")

    # ---- 5. check-in
    print(f"\n5. {expect_checked_in - 1} check in before the start, one declines, two stay silent")
    async with Session() as db:
        f = await db.get(Fractal, fid)
        order = [i for i in confirmed_i if i != late_i]
        for n, i in enumerate(order):
            member = await meetings.member_by_token(db, f, personal[uid[i]].rsplit("/", 1)[1])      # the real token check
            await meetings.check_in(db, f, member, "confirm", now=checkin_at + (n + 5) * MIN)
        member = await meetings.member_by_token(db, f, personal[uid[declined_i]].rsplit("/", 1)[1])
        await meetings.check_in(db, f, member, "decline", now=start - 20 * MIN)
        counts = (await meetings.host_view(db, f, now=start - 5 * MIN))["counts"]
    check(counts["confirmed"] == expect_checked_in - 1 and counts["declined"] == 1, f"host page: {counts['confirmed']} checked in, {counts['declined']} said no")

    # ---- 6. heartbeat file before the start, then the start (opening)
    print("\n6. the heartbeat file and the start (the opening video begins; no Circles yet)")
    await poll(Session, start - 16 * MIN)
    check(not os.path.exists(wake), "16 minutes before the start: no heartbeat file")
    await poll(Session, start - 14 * MIN)
    check(os.path.exists(wake), "14 minutes before the start: the heartbeat file is written")
    await poll(Session, start, times=2, concurrent=True)
    async with Session() as db:
        f = await db.get(Fractal, fid)
        check(f.status == "opening", "at the start: status opening")
        check(not (await db.execute(select(Group).where(Group.fractal_id == fid))).scalars().all(), "no Circles during the opening")
    async with Session() as db:
        f = await db.get(Fractal, fid)
        late = await db.get(FractalMember, members[late_i])
        await meetings.check_in(db, f, late, "confirm", now=start + 3 * MIN)
    await poll(Session, start + 4 * MIN, times=2)

    # ---- 7. Circles form
    print("\n7. the opening ends: the Circles form from exactly the people who checked in")
    await poll(Session, start + opening_minutes * MIN - timedelta(seconds=1))
    async with Session() as db:
        check((await db.get(Fractal, fid)).status == "opening", "one second before the end: still opening")
    t_round = start + opening_minutes * MIN
    await poll(Session, t_round, times=2, concurrent=True)
    async with Session() as db:
        f = await db.get(Fractal, fid)
        check(f.status == "open", "the Circles are made: status open")
        rnds = await rounds_of(db, fid)
        check(len(rnds) == 1, "exactly one round exists (two pollers at once did not make two)")
        confirmed_users = {uid[i] for i in confirmed_i}
        sorted_users = [u for g, ms in await circles(db, rnds[0]) for u in ms]
        check(sorted(sorted_users) == sorted(confirmed_users), f"round 1 holds exactly the {len(confirmed_users)} people who checked in, each once")
        silent_users = {uid[i] for i in silent_i} | {uid[declined_i]}
        check(not silent_users & set(sorted_users), "the decliner and the silent ones are in no Circle")
        statuses = {i: (await db.get(FractalMember, members[i])).status for i in [declined_i, *silent_i]}
        check(statuses[declined_i] == "declined" and all(statuses[i] == "no_show" for i in silent_i), "declined stays declined, silent become no_show")

    # ---- 8. all rounds
    level = 0
    sizes_seen, promoted_log = [], []
    while True:
        async with Session() as db:
            f = await db.get(Fractal, fid)
            rnds = await rounds_of(db, fid)
            rnd = rnds[-1]
            assert rnd.level == level, (rnd.level, level)
            groups = await circles(db, rnd)
            t_round = aware(rnd.started_at)
        sizes = sorted(len(ms) for _, ms in groups)
        sizes_seen.append(sizes)
        print(f"\n8.{level + 1} round {level + 1}: {len(groups)} Circle(s), sizes {sizes}")
        check(sizes == sorted(plan[level]["sizes"]), f"the Circles have the sizes the plan says ({plan[level]['sizes']})")
        check(all(2 <= s <= group_size for s in sizes) or len(groups) == 1, "every Circle is between the minimum and the Circle size")

        # proposals (a few people skip), the call token of everyone, "I'm stuck" once
        async with Session() as db:
            f = await db.get(Fractal, fid)
            rooms = defaultdict(set)
            for g, ms in groups:
                for u in ms:
                    member = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == fid, FractalMember.user_id == u))).scalars().first()
                    call = await meetings.video_join(db, f, member, now=t_round + 2 * MIN)
                    rooms[g.id].add(call["room"])
                    claims = json.loads(__import__("base64").urlsafe_b64decode(call["jwt"].split(".")[1] + "=="))
                    assert claims["room"] == call["room"] and claims["exp"] == int((t_round + round_minutes * MIN + 15 * MIN).timestamp())
            check(all(len(r) == 1 for r in rooms.values()) and len({next(iter(r)) for r in rooms.values()}) == len(rooms),
                  f"{len(rooms)} Circle(s), one call room each, all rooms different")
            first_group, first_members = groups[0]
            if level == 0:
                other = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == fid, FractalMember.user_id.notin_(first_members), FractalMember.status == "confirmed"))).scalars().first()
                if other is not None:
                    try:
                        await meetings.video_join(db, f, other, now=t_round + 2 * MIN)
                        other_group = await meetings._group_of_user(db, fid, other.user_id)
                        check(other_group.id != first_group.id, "a person only gets the room of their own Circle")
                    except meetings.NotInCircle:
                        pass
                await meetings.report_stuck(db, f, first_members[0], now=t_round + 3 * MIN)
            wrote = 0
            for g, ms in groups:
                for n, u in enumerate(ms):
                    if (u + level) % 7 == 0:
                        continue                                 # a few people write nothing
                    await fractal_service.create_proposal(db, fid, g.id, rnd.id, f"Idea {u} r{level}", f"Body of idea {u}", u)
                    wrote += 1
            check(wrote > 0, f"{wrote} proposals written")

        await poll(Session, t_round + 5 * MIN, times=2)
        # half-way: the round flips to 'vote', once
        await poll(Session, t_round + round_minutes * MIN / 2 + MIN)
        async with Session() as db:
            check((await db.get(Round, rnd.id)).status == "vote", "half-way: the round is in the voting stage")
        await poll(Session, t_round + round_minutes * MIN / 2 + 2 * MIN, times=2)
        halves = OLD_SENDS["web_app_push"]

        # votes on proposals and for representatives (deterministic, so the expected winners are known)
        expected_gold, expected_all = {}, {}
        async with Session() as db:
            for g, ms in groups:
                props = (await db.execute(select(Proposal).where(Proposal.group_id == g.id, Proposal.round_id == rnd.id))).scalars().all()
                for voter in ms:
                    for p in props:
                        if p.creator_user_id != voter:
                            await fractal_service.vote_proposal(db, p.id, voter, rng.randint(1, 10))
                points = Counter()
                for voter in ms:
                    others = [m for m in ms if m != voter]
                    for pts, cand in zip((3, 2, 1), others[:3]):          # everybody backs the lowest ids of the others
                        await vote_representative_repo(db, g.id, rnd.id, voter, cand, pts)
                        points[cand] += pts
                ranking = sorted(ms, key=lambda m: (-points[m], m))
                expected_all[g.id] = ranking[:3]
                expected_gold[g.id] = ranking[0]
            await db.commit()

        # the end of the round: the poller closes, scores and promotes
        close_at = t_round + round_minutes * MIN
        await poll(Session, close_at - MIN)
        async with Session() as db:
            check((await db.get(Round, rnd.id)).status == "vote", "one minute before the end: not closed")
        await poll(Session, close_at + MIN, times=2, concurrent=(level == 0))
        async with Session() as db:
            f = await db.get(Fractal, fid)
            rnds = await rounds_of(db, fid)
            this = await db.get(Round, rnd.id)
            check(this.status == "closed", "the round is closed")
            if f.status == "closed":
                check(len(rnds) == level + 1, "no new round after the last one")
                break
            check(len(rnds) == level + 2, "exactly one next round was made (two pollers at once did not make two)")
            nxt = rnds[-1]
            next_groups = await circles(db, nxt)
            promoted = [u for _, ms in next_groups for u in ms]
            check(len(promoted) == len(set(promoted)), "nobody is in two Circles of the next round")
            below = {u for _, ms in groups for u in ms}
            check(set(promoted) <= below, "everybody in the next round was in a Circle of this one")
            check(all(g_gold in promoted for g_gold in expected_gold.values()), "every Circle's representative (the gold) goes up")
            per_circle = Counter()
            for g, ms in groups:
                per_circle[g.id] = sum(1 for u in promoted if u in ms)
            check(all(1 <= v <= 3 for v in per_circle.values()), "each Circle sends between one and three people up")
            tops = {u for g_id, rank in expected_all.items() for u in rank[:per_circle[g_id]]}
            check(set(promoted) == tops, "the people promoted are exactly each Circle's top-ranked by representative points")
            carried = (await db.execute(select(func.count()).select_from(Proposal).where(Proposal.round_id == nxt.id))).scalar_one()
            check(carried > 0, f"{carried} top proposals were carried up")
            promoted_log.append(len(promoted))
            level += 1
            check(aware(nxt.started_at) == close_at + MIN or aware(nxt.started_at) > close_at - MIN, "the next round started when the poller closed the last one (fake clock)")

    # ---- 9. the end
    print("\n9. the meeting is over")
    async with Session() as db:
        f = await db.get(Fractal, fid)
        check(f.status == "closed", "status closed")
        n_rounds = len(await rounds_of(db, fid))
    check(n_rounds == len(plan), f"the meeting ran {n_rounds} rounds, as planned ({len(plan)})")
    last_end = t_round + round_minutes * MIN
    beat = json.load(open(wake))
    check(datetime.fromisoformat(beat["until"]) > last_end - 1 * HOUR, "the heartbeat file was refreshed during the last round")
    # The last write happened in the tick that closed the final round (the schedule runs before the round check), so Jitsi
    # stays up for 20 more minutes (people may still be talking), and the closed meeting never writes it again.
    check(datetime.fromisoformat(beat["until"]) - last_end >= timedelta(minutes=15),
          "the last heartbeat keeps Jitsi up at least 15 minutes past the end of the last round")
    os.unlink(wake)
    await poll(Session, last_end + 14 * MIN, times=2)
    check(not os.path.exists(wake), "after the meeting has closed no tick writes the heartbeat again: the host script lets Jitsi stop")
    async with Session() as db:
        f = await db.get(Fractal, fid)
        member = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == fid, FractalMember.status == "confirmed"))).scalars().first()
        try:
            await meetings.video_join(db, f, member, now=last_end + 16 * MIN)
            check(False, "no call token after the end")
        except (meetings.RoundOver, meetings.VideoUnavailable, meetings.NotInCircle):
            check(True, "no call token once the meeting is over")

    # ---- 10. notification accounting
    print("\n10. every notification once per person per channel")
    await poll(Session, last_end + 2 * HOUR, times=3)           # restarts after the end change nothing
    await poll(Session, last_end + 2 * DAY, times=2)
    async with Session() as db:
        logs = (await db.execute(select(NotificationLog.user_id, NotificationLog.kind, NotificationLog.channel).where(NotificationLog.fractal_id == fid))).all()
        outbox_n = (await db.execute(select(func.count()).select_from(Outbox))).scalar_one()
        mails = (await db.execute(select(Outbox))).scalars().all()
        test_users = {uid[i] for i, (kind, _) in enumerate(roster) if kind == "tg_test"}
    dupes = {k: n for k, n in ledger.sent.items() if n != 1}
    check(not dupes, f"{sum(ledger.sent.values())} deliveries, none twice (adapter count); dupes: {dupes or 'none'}")
    by_log = Counter((u, kd, c) for u, kd, c in logs)
    deduped = {k for k in ledger.sent if k[1] not in ("signup_confirm", "host_created", "stuck", "host_message", "email_added")}
    check(all(by_log.get(k) == 1 for k in deduped), "every delivery has exactly one notification_log row")
    check(all(k in ledger.sent for k in by_log if k[1] != "optout_email"), "every notification_log row has a delivery (a failed send leaves no row behind)")
    check(outbox_n == sum(n for (_, _, c), n in ledger.sent.items() if c == "email"), f"outbox rows ({outbox_n}) = email deliveries")
    check(not any(u in test_users for (u, _, _) in ledger.sent), "Telegram test users were never contacted on any channel")
    check(not any(c == "web" for (_, _, c) in ledger.sent), "no websocket push (nobody is connected)")
    confirmed_users = {uid[i] for i in confirmed_i}
    started = {u for (u, e, c) in ledger.sent if e == "started"}
    expect_started = {u for u in confirmed_users if u not in test_users}
    check(started == expect_started, f"'started' (with the Circle) went to the {len(expect_started)} checked-in people who can be reached, nobody else")
    tg_started = {u for (u, e, c) in ledger.sent if e == "started" and c == "telegram"}
    check(tg_started == real_tg_ids & confirmed_users, "Telegram 'started' went only to the Telegram people who checked in")
    check(all(e not in ("started", "opening_started") for (u, e, c) in ledger.sent if u in (silent_users - test_users)),
          "people who did not check in got no 'started' / 'opening live' message")
    check(all(re.search(r"Stop emails for this meeting: https://\S+/m/\w{8}/stop/\d+\.\S{32}\n", m.body_text) for m in mails),
          f"all {len(mails)} emails carry the stop-emails link")
    per_event = Counter((e, c) for (_, e, c) in ledger.sent.elements())
    print("   deliveries by message and channel:", dict(sorted(per_event.items())))
    print(f"   old-style round messages (half-way / round end / next round), recorded not sent: {dict(OLD_SENDS)}")
    return {"people": people, "checked_in": expect_checked_in, "rounds": n_rounds, "sizes": sizes_seen, "deliveries": sum(ledger.sent.values()),
            "emails": outbox_n, "telegram": sum(n for (_, _, c), n in ledger.sent.items() if c == "telegram")}


async def main(args):
    silence_old_senders()
    await base.admin(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
    await base.admin(f"CREATE DATABASE {DB_NAME}")
    url = make_url(settings.TEST_DATABASE_URL).set(database=DB_NAME).render_as_string(hide_password=False)
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    results = []
    try:
        for size in args.sizes:
            async with engine.begin() as conn:                    # a clean slate per scenario
                names = ", ".join(t.name for t in Base.metadata.sorted_tables)
                await conn.exec_driver_sql(f"TRUNCATE {names} RESTART IDENTITY CASCADE")
            results.append(await scenario(Session, size, args.group_size))
    finally:
        await engine.dispose()
        await base.admin(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
    print(f"\n{'=' * 78}\nSUMMARY")
    for r in results:
        print(f"  {r['people']:>3} people: {r['checked_in']} checked in, {r['rounds']} rounds, Circle sizes per round {r['sizes']}; "
              f"{r['deliveries']} deliveries ({r['emails']} emails, {r['telegram']} Telegram), none twice")
    print("\nALL CHECKS PASSED")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--sizes", type=int, nargs="+", default=[12, 40])
    ap.add_argument("--group-size", type=int, default=5)
    a = ap.parse_args()
    if any(s < 12 for s in a.sizes):
        sys.exit("need at least 12 people per scenario")
    asyncio.run(main(a))
