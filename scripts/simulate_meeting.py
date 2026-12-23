"""Scripted run of the whole meeting flow with a fake clock (no browser, no SMTP, no Telegram).

    docker compose -f docker-compose.dev.yml -p fractal-dev exec -T app python scripts/simulate_meeting.py [--people 12 --checkin 10 --group-size 5]

create -> 12 sign-ups (email + two Telegram test users) -> verify addresses from the mails
-> advance the clock through every reminder -> check-in opens -> 10 people check in
-> start -> assert the Circles contain exactly those 10.
Then a meeting with a video call per Circle (dummy Jitsi settings, no Jitsi needed): the heartbeat file for the
on-demand Jitsi script appears 15 minutes before the start and not before, every Circle gets its own room, a person
gets a token only for their own room, and the file is no longer written 15 minutes after the round ends.
Then a second meeting WITH an opening video: the poller moves it to `opening` at the start time, no Circles
form until the opening ends (minutes elapsed, or the host presses "Start circles now"), a late check-in inside
the grace minutes is sorted too, and the dashboard banner says "write one idea" once the Circles exist.

It talks to the service layer with an injected clock, using the real token checks (the personal
link in each mail is the only way it identifies a person, like a real attendee). It runs on its own
throw-away database (fractal_sim_<pid>, created next to the dev database and dropped at the end), so the
dev app's data is never touched. Exits 1 on the first failed assertion.
"""
import argparse
import asyncio
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import asyncpg
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from config.settings import settings
from infrastructure.db.session import Base
import infrastructure.models  # noqa: F401
from infrastructure.models import Contact, Group, GroupMember, NotificationLog, Outbox, Round, User
from services import guidance, meeting_service as meetings, video, video_wake

DB_NAME = f"fractal_sim_{os.getpid()}"      # one throw-away database per run
MIN, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)
OK = True


def check(condition, text):
    global OK
    print(("  ok    " if condition else "  FAIL  ") + text)
    if not condition:
        OK = False
        raise SystemExit(f"assertion failed: {text}")


async def admin(sql):
    url = make_url(settings.TEST_DATABASE_URL)
    conn = await asyncpg.connect(host=url.host, port=url.port or 5432, user=url.username, password=url.password, database="postgres")
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


def mail_links(body: str):
    base = settings.public_base_url.rstrip("/")
    return re.findall(re.escape(base) + r"(/m/\w+/(?:me|verify|host)/[\w.-]+)", body)


async def main(args):
    await admin(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")
    await admin(f"CREATE DATABASE {DB_NAME}")
    url = make_url(settings.TEST_DATABASE_URL).set(database=DB_NAME).render_as_string(hide_password=False)
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    try:
        async with Session() as db:
            await run(db, args)
        async with Session() as db:
            await run_opening(db, args)
        async with Session() as db:
            await run_video(db, args)
    finally:
        await engine.dispose()
        await admin(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE)")


async def run(db, args):
    t0 = datetime(2027, 3, 1, 9, 0, tzinfo=timezone.utc)          # "now" when the host creates the meeting
    start = t0 + 20 * DAY + 9 * HOUR                                # 2027-03-21 18:00 UTC

    print(f"\n1. host creates the meeting (fake now {t0:%Y-%m-%d %H:%M}, start {start:%Y-%m-%d %H:%M} UTC)")
    created = await meetings.create_meeting(
        db, name="Simulated town hall", description="A scripted run", start_at=start, group_size=args.group_size,
        min_participants=4, host_email="host@example.com", now=t0)
    f = created.fractal
    check(f.status == "waiting" and f.slug, f"meeting {f.slug} is waiting; invite {created.invite_url}")
    host_mail = (await db.execute(select(Outbox).where(Outbox.to_address == "host@example.com"))).scalars().one()
    check(mail_links(host_mail.body_text)[0].endswith(created.host_url.rsplit("/", 1)[1]), "the host got the host link by email")

    print(f"\n2. {args.people} people sign up (early ones, two email people just over a day before the start, two on Telegram)")
    telegram_ids = ["20001", "20002"]                                # numeric test-user ids: never contacted
    n_email = args.people - len(telegram_ids)
    late = {n_email - 2, n_email - 1}                                # these two sign up the day before
    signups = []
    for i in range(args.people):
        if i in late:
            when = start - 1 * DAY - (i - (n_email - 3)) * HOUR      # 25 and 26 hours before
        else:
            when = t0 + i * 2 * HOUR
        if i < n_email:
            r = await meetings.signup_email(db, f, f"person{i}@example.com", f"Person{i} Test", now=when)
        else:
            r = await meetings.signup_telegram(db, f, telegram_ids[i - n_email], f"Tele{i}", now=when)
        signups.append((r.member, when, i < n_email))
    check(len(signups) == args.people, f"{args.people} members signed up")

    print("\n3. email people press the verify link in their mail (reminders only go to verified addresses)")
    mails = (await db.execute(select(Outbox).where(Outbox.subject.like("You are signed up%")))).scalars().all()
    personal = {}   # member id -> personal path (from the mail, as a real attendee would have it)
    for mail in mails:
        links = {kind: path for path in mail_links(mail.body_text) for kind in [path.split("/")[3]]}
        res = await meetings.verify_contact(db, links["verify"].rsplit("/", 1)[1], f.slug, now=t0 + 1 * DAY)
        personal[res.contact.user_id] = links["me"]
    check(len(personal) == n_email, f"{n_email} addresses verified")
    # Telegram people have no mail: their link comes from the Telegram message; build it the same way the service does
    for member, _, is_email in signups:
        if not is_email:
            personal[member.user_id] = meetings.personal_path(f, member)

    print("\n4. the poller ticks every 30 minutes up to the start: reminders, check-in message")
    now = t0 + 2 * DAY
    checkin_at = start - 60 * MIN
    while now < checkin_at - MIN:
        await meetings.run_schedule(db, now)
        now += 30 * MIN
    await meetings.run_schedule(db, checkin_at - MIN)
    kinds = {}
    for kind, in (await db.execute(select(NotificationLog.kind).where(NotificationLog.channel == "email"))).all():
        kinds[kind] = kinds.get(kind, 0) + 1
    print("   email messages logged before check-in opens:", dict(sorted(kinds.items())))
    early = n_email - 2
    check(kinds.get("reminder_2w") == early and kinds.get("reminder_3d") == early,
          f"2-week and 3-day reminders went to the {early} early sign-ups only")
    check(kinds.get("reminder_1d") == n_email, f"the 1-day reminder went to all {n_email} email people (the late two got only this one)")
    late_ids = [m.user_id for k, (m, _, _) in enumerate(signups) if k in late]
    late_kinds = sorted(k for k, in (await db.execute(select(NotificationLog.kind).where(
        NotificationLog.user_id.in_(late_ids), NotificationLog.channel == "email"))).all())
    check(late_kinds == ["reminder_1d", "reminder_1d"], "a person who signed up the day before gets no 2-week or 3-day reminder")
    check("checkin_open" not in kinds, "no check-in message before T-60 minutes")
    await db.refresh(f)
    check(f.status == "waiting", "meeting still waiting before the check-in window")

    print("\n5. T-60: check-in opens")
    await meetings.run_schedule(db, checkin_at)
    await db.refresh(f)
    check(f.status == "checkin", "status is now checkin")
    email_ids = [m.user_id for m, _, e in signups if e]
    got = {u for u, in (await db.execute(select(NotificationLog.user_id).where(
        NotificationLog.kind == "checkin_open", NotificationLog.channel == "email"))).all()}
    check(got == set(email_ids), "everyone with a verified email got the check-in message")

    print(f"\n6. {args.checkin} of {args.people} check in through their personal links; one says no; one stays silent")
    members = {m.user_id: m for m, _, _ in signups}
    order = [m for m, _, _ in signups]
    coming, declining, silent = order[:args.checkin], order[args.checkin], order[args.checkin + 1:]
    for k, m in enumerate(coming):
        token = personal[m.user_id].rsplit("/", 1)[1]
        member = await meetings.member_by_token(db, f, token)             # the real token check
        await meetings.check_in(db, f, member, "confirm", now=checkin_at + (k + 1) * MIN)
    token = personal[declining.user_id].rsplit("/", 1)[1]
    await meetings.check_in(db, f, await meetings.member_by_token(db, f, token), "decline", now=checkin_at + 20 * MIN)
    counts = (await meetings.host_view(db, f, now=start - 5 * MIN))["counts"]
    check(counts["confirmed"] == args.checkin and counts["declined"] == 1, f"host page counts: {counts['confirmed']} checked in, {counts['declined']} said no")

    print("\n7. start time: the poller sorts the people who checked in")
    await meetings.run_schedule(db, start)
    await db.refresh(f)
    check(f.status == "open", "status is open (round 1 running)")
    groups = (await db.execute(select(Group).where(Group.fractal_id == f.id).order_by(Group.id))).scalars().all()
    in_groups = []
    for g in groups:
        rows = (await db.execute(select(GroupMember.user_id).where(GroupMember.group_id == g.id))).scalars().all()
        in_groups.append(sorted(rows))
        print(f"   Circle {len(in_groups)}: {len(rows)} people")
    flat = sorted(u for g in in_groups for u in g)
    check(flat == sorted(m.user_id for m in coming), f"the Circles contain exactly the {args.checkin} people who checked in")
    check(len(flat) == len(set(flat)), "nobody is in two Circles")
    left_out = {m.user_id for m in [declining, *silent]}
    check(not left_out & set(flat), "the one who said no and the silent ones are not in any Circle")
    statuses = {m.user_id: (await db.get(type(m), m.id)).status for m in [declining, *silent]}
    check(statuses[declining.user_id] == "declined" and all(statuses[s.user_id] == "no_show" for s in silent),
          "declined stays declined; the silent ones are marked no_show")
    started = {u for u, in (await db.execute(select(NotificationLog.user_id).where(
        NotificationLog.kind == "started", NotificationLog.channel == "email"))).all()}
    check(started == {m.user_id for m in coming if m.user_id in email_ids}, "only checked-in email people got the 'started' message with their Circle")

    print("\n8. what each page would show (ui_state from member_view)")
    for m in [coming[0], declining, silent[0] if silent else declining]:
        v = await meetings.member_view(db, f, m, now=start + MIN)
        print(f"   {m.status:<10} -> screen '{v['ui_state']}'" + (f", Circle {v['circle']['circle_number']} of {v['circle']['circle_count']}" if v["circle"] else ""))
    v = await meetings.member_view(db, f, coming[0], now=start + MIN)
    check(v["ui_state"] == "started" and v["dashboard"]["web_id"] == (await db.get(User, coming[0].user_id)).telegram_id,
          "a checked-in person gets the 'started' screen and the dashboard web id")

    print("\nsend again: running the poller twice changes nothing")
    before = len((await db.execute(select(NotificationLog))).scalars().all())
    await meetings.run_schedule(db, start + MIN)
    await meetings.run_schedule(db, start + 2 * MIN)
    after = len((await db.execute(select(NotificationLog))).scalars().all())
    check(before == after, "no message was sent twice")
    print("\nALL CHECKS PASSED")


async def run_opening(db, args):
    """A meeting with an opening video: Circles form only after it ends (or the host ends it)."""
    print("\n\n=== second meeting: with an opening video ===")
    t0 = datetime(2027, 4, 1, 9, 0, tzinfo=timezone.utc)
    start = t0 + 5 * DAY
    video = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    created = await meetings.create_meeting(
        db, name="Opening test", start_at=start, group_size=args.group_size, min_participants=4,
        host_email="host2@example.com", opening={"url": video, "minutes": 10, "kind": "recorded"}, now=t0)
    f = created.fractal
    check(meetings.has_opening(f), "the meeting has an opening (YouTube, recorded, 10 minutes)")
    try:
        await meetings.create_meeting(db, name="Bad", start_at=start, opening={"url": "https://evil.example/x"}, now=t0)
        check(False, "a video address outside YouTube/Vimeo is refused")
    except meetings.Invalid as exc:
        check(exc.extra.get("field") == "opening", "a video address outside YouTube/Vimeo is refused with a clear message")

    people = [await meetings.signup_email(db, f, f"op{i}@example.com", f"Op{i} Test", now=t0 + i * HOUR) for i in range(args.people)]
    for r in people:
        for c in (await db.execute(select(Contact).where(Contact.user_id == r.user.id))).scalars():
            c.verified_at = t0 + DAY
    await db.commit()
    members = [r.member for r in people]

    print("\n1. check-in opens; some check in")
    checkin_at = start - 60 * MIN
    await meetings.run_schedule(db, checkin_at)
    coming = members[:args.checkin]
    for k, m in enumerate(coming):
        await meetings.check_in(db, f, m, "confirm", now=checkin_at + (k + 1) * MIN)

    print("\n2. start time: the opening begins, no Circles yet")
    await meetings.run_schedule(db, start)
    await db.refresh(f)
    check(f.status == "opening", "status is opening")
    check(not (await db.execute(select(Group).where(Group.fractal_id == f.id))).scalars().all(), "no Circles exist during the opening")
    v = await meetings.member_view(db, f, coming[0], now=start + 2 * MIN)
    check(v["ui_state"] == "opening" and "dQw4w9WgXcQ" in v["opening"]["embed"]["src"] and "start=120" in v["opening"]["embed"]["src"],
          "a checked-in person sees the opening, starting 120 s in (a latecomer joins mid-video)")
    kinds = {k for k, in (await db.execute(select(NotificationLog.kind).where(NotificationLog.fractal_id == f.id))).all()}
    check("opening_started" in kinds and "started" not in kinds, "'the opening is live' went out; 'started' has not")

    print("\n3. a late check-in inside the 5 grace minutes is still sorted; the poller runs twice")
    late = members[args.checkin]
    await meetings.check_in(db, f, late, "confirm", now=start + 3 * MIN)
    await meetings.run_schedule(db, start + 4 * MIN)
    await meetings.run_schedule(db, start + 4 * MIN)
    await db.refresh(f)
    check(f.status == "opening", "still opening at minute 4")

    print("\n4. the opening's minutes run out: Circles form with exactly the people who checked in")
    await meetings.run_schedule(db, start + 10 * MIN - timedelta(seconds=1))
    await db.refresh(f)
    check(f.status == "opening", "one second before the end: still opening")
    await meetings.run_schedule(db, start + 10 * MIN)
    await db.refresh(f)
    check(f.status == "open", "at the end: status open")
    groups = (await db.execute(select(Group).where(Group.fractal_id == f.id))).scalars().all()
    flat = []
    for g in groups:
        flat += [u for u, in (await db.execute(select(GroupMember.user_id).where(GroupMember.group_id == g.id))).all()]
    flat.sort()
    check(flat == sorted(m.user_id for m in [*coming, late]), f"the Circles hold the {args.checkin + 1} people who checked in")
    check("started" in {k for k, in (await db.execute(select(NotificationLog.kind).where(NotificationLog.fractal_id == f.id))).all()}, "'started' went out when the Circles formed")
    state = await guidance.load_state(db, coming[0].user_id, f.id)
    step = guidance.guide(state, start + 11 * MIN)
    check(step["step"] == "write_idea" and "One sentence is enough" in step["text"], "the banner tells the first person to write one idea")

    print("\n5. third meeting: the host ends the opening early")
    start2 = t0 + 6 * DAY
    f2 = (await meetings.create_meeting(db, name="Early end", start_at=start2, group_size=args.group_size, min_participants=4,
                                        opening={"url": "https://vimeo.com/76979871", "minutes": 60, "kind": "live"}, now=t0)).fractal
    others = [(await meetings.signup_email(db, f2, f"early{i}@example.com", f"Early{i}", now=t0 + i * HOUR)).member for i in range(6)]
    for m in others:
        await meetings.check_in(db, f2, m, "confirm", now=start2 - 30 * MIN)
    await meetings.run_schedule(db, start2)
    await db.refresh(f2)
    check(f2.status == "opening", "second meeting is in its (60 minute) opening")
    v = await meetings.member_view(db, f2, others[0], now=start2 + 5 * MIN)
    check("#t=" not in v["opening"]["embed"]["src"], "a live stream gets no start offset")
    await meetings.start_circles(db, f2, now=start2 + 7 * MIN)
    await db.refresh(f2)
    check(f2.status == "open" and (await db.execute(select(Group).where(Group.fractal_id == f2.id))).scalars().first() is not None,
          "'Start circles now' made the Circles at minute 7")
    await meetings.run_schedule(db, start2 + 61 * MIN)
    check(len((await db.execute(select(Round).where(Round.fractal_id == f2.id))).scalars().all()) == 1, "the old end time passing changed nothing")
    print("\nOPENING CHECKS PASSED")


async def run_video(db, args):
    """Video per Circle with the whole flow on a fake clock. Jitsi itself is not needed: only the app's side."""
    import base64
    import json
    import tempfile
    print("\n\n=== third meeting: a video call per Circle ===")
    wake = os.path.join(tempfile.mkdtemp(prefix="sim-wake-"), "jitsi_wanted.json")
    settings.JITSI_DOMAIN, settings.JITSI_APP_ID, settings.JITSI_JWT_SECRET = "meet.sim.test", "fractal", "dummy-secret-for-the-simulation"
    settings.JITSI_WAKE_FILE = wake

    async def jitsi_is_up(*a, **k):
        return True
    video.ready = jitsi_is_up

    t0 = datetime(2027, 5, 1, 9, 0, tzinfo=timezone.utc)
    start = t0 + 3 * DAY
    f = (await meetings.create_meeting(db, name="Video test", start_at=start, group_size=args.group_size, min_participants=4,
                                       round_time=30, video={"provider": "jitsi", "rounds": 1}, now=t0)).fractal
    members = [(await meetings.signup_email(db, f, f"v{i}@example.com", f"Vera{i} Test", now=t0 + i * HOUR)).member for i in range(args.people)]
    for r in (await db.execute(select(Contact))).scalars():
        r.verified_at = t0 + DAY
    await db.commit()
    check(not os.path.exists(wake), "no heartbeat file exists yet")

    print("\n1. the heartbeat file: absent until 15 minutes before the start")
    await meetings.run_schedule(db, start - 2 * HOUR)
    await meetings.run_schedule(db, start - 16 * MIN)
    check(not os.path.exists(wake), "2 hours and 16 minutes before the start: the file is not written")
    await meetings.run_schedule(db, start - 14 * MIN)
    check(os.path.exists(wake), "14 minutes before the start: the file is written")
    beat = json.load(open(wake))
    check(datetime.fromisoformat(beat["until"]) == start - 14 * MIN + timedelta(minutes=20), "until = now + 20 minutes")

    print("\n2. check-in, start, rooms")
    coming = members[:args.checkin]
    for k, m in enumerate(coming):
        await meetings.check_in(db, f, m, "confirm", now=start - 10 * MIN + k * timedelta(seconds=10))
    await meetings.run_schedule(db, start)
    await db.refresh(f)
    check(f.status == "open", "the meeting is open")
    os.unlink(wake)
    await meetings.run_schedule(db, start + 10 * MIN)
    check(os.path.exists(wake), "while the round runs the poller keeps the file fresh")

    rooms = {}
    for m in coming:
        v = await meetings.member_view(db, f, m, now=start + 2 * MIN)
        check(v["video"]["enabled"] and v["video"]["provider"] == "jitsi" and "jwt" not in json.dumps(v), "the page data says 'call', and holds no token")
        call = await meetings.video_join(db, f, m, now=start + 2 * MIN)
        claims = json.loads(base64.urlsafe_b64decode(call["jwt"].split(".")[1] + "=="))
        check(claims["room"] == call["room"] == v["video"]["room"], "token room = the Circle's room")
        check(claims["exp"] == int((start + 30 * MIN + 15 * MIN).timestamp()), "token expires 15 minutes after the round ends")
        rooms.setdefault(v["circle"]["group_id"], set()).add(call["room"])
    check(len(rooms) >= 2 and all(len(r) == 1 for r in rooms.values()), f"{len(rooms)} Circles, one room each")
    check(len({next(iter(r)) for r in rooms.values()}) == len(rooms), "the Circles' rooms all differ")
    silent = members[args.checkin]
    try:
        await meetings.video_join(db, f, silent, now=start + 2 * MIN)
        check(False, "a person who did not check in gets no token")
    except meetings.NotInCircle:
        check(True, "a person who did not check in gets no token")

    print("\n3. the round ends, the file stops being written")
    os.unlink(wake)
    await meetings.run_schedule(db, start + 30 * MIN + 14 * MIN)
    check(os.path.exists(wake), "14 minutes after the round ended: still written")
    os.unlink(wake)
    await meetings.run_schedule(db, start + 30 * MIN + 16 * MIN)
    check(not os.path.exists(wake), "16 minutes after the round ended: not written, the host script lets Jitsi stop")
    try:
        await meetings.video_join(db, f, coming[0], now=start + 30 * MIN + 16 * MIN)
        check(False, "no token once the round is long over")
    except meetings.RoundOver:
        check(True, "no token once the round is long over")
    print("\nVIDEO CHECKS PASSED")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--people", type=int, default=12)
    ap.add_argument("--checkin", type=int, default=10)
    ap.add_argument("--group-size", type=int, default=5)
    a = ap.parse_args()
    if not 4 <= a.checkin <= a.people - 2:
        sys.exit("need 4 <= checkin <= people - 2")
    asyncio.run(main(a))
