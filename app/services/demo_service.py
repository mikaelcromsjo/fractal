# app/services/demo_service.py
"""The demo: a scripted, playable meeting with made-up people ("/demo").

A demo is a REAL meeting (`meeting_service.create_meeting`) with `meta["demo"] = True`. Everything the visitor sees is
the real flow: invite page, personal page, check-in, Circles, proposals, ratings, representatives, promotion, the
last Circle. What is added here:

  * the seeded people (real users and members, `telegram_id = "demo-<uuid>"`, no contacts, so nothing can be delivered;
    `notify()` also refuses to deliver anything for a demo meeting);
  * the DIRECTOR: a state machine over the script (see STAGES). `director_state()` says where the visitor is (derived
    from the facts in the database, not from a counter) and what the ONE button does; `step()` presses it.
    A step is idempotent: the request names the step it was shown on (`from_step`) and the action; anything else
    changes nothing. One step at a time; a per-meeting lock makes two presses at once safe;
  * the TIME MACHINE: "fly forward by D" moves the meeting's OWN stored schedule earlier by D (start time, sign-up and
    check-in times, round start times) and then runs the real schedule step (`meeting_service.advance`,
    `fractal_service.check_round`) with the real clock. So reminders, the check-in window, the half-time lock, closing and
    promotion are the real code, only the dates were moved. Nothing is mocked and no clock is patched;
  * the seeded people acting through the SAME service functions real people use (`check_in`, `create_proposal`,
    `create_comment`, `vote_proposal`, `vote_comment`, `vote_representative_repo`), staggered with small asyncio
    delays (PACE) so the visitor sees ideas arrive;
  * `purge_demo()` / `purge_expired()` (the poller removes a demo 24 hours after it was made), the cap on live demos.

Content (people, ideas, comments, texts) is in `demo/content.py`, chosen with a seed so a run can be repeated.

The script, as the visitor sees it (STAGES, "Step N of 10"):
   1 invite      sign up with a name (no email, nothing sent)
   2 signed_up   [Skip ahead 2 weeks]  time flies: 2 weeks, 3 days, 1 day, 1 hour before (reminders that WOULD be sent)
   3 checkin     the visitor presses "I'm coming" (the real button)
   4 waiting     [Start the meeting]
   5 opening     the puppet speaks the opening (voice, captions, Skip)  [Go to my Circle]  -> the real start: Circles form
   6 write_idea  the visitor writes ONE idea in the real Circle page
   7 rate        two ideas arrive from others (automatic step); rate and comment  [Jump to half time]
   8 pick_reps   proposals are locked (real halfway); pick 3 people  [End the round]  -> close, promotion
   9 final       the new LAST Circle: information only  (automatic step: more activity)  [Skip to end]
  10 done        what you just saw; "Make your own meeting", "Play again"

The "With video call" version has ONE more step, 11 in all: "call" comes right after the opening (before write_idea). Its first
meeting is set to ONE hour (round_time 60), the Circle starts with the (simulated) call, and the director bars stay on the
call page; "Leave the call" ends the step. A visitor who writes an idea without the call simply moves on to "rate".

Nothing here logs tokens or secrets.
"""
import asyncio
import json
import logging
import os
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from uuid import uuid4

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from demo import content
from infrastructure.models import (
    Comment, CommentVote, Contact, Fractal, FractalMember, Group, GroupMember, HelpRequest,
    NotificationLog, Proposal, ProposalVote, QueueItem, RepresentativeSelection, RepresentativeVote, Round, RoundTree,
    User,
)
from repositories.fractal_repos import get_last_round_repo
from services import fractal_service, meeting_service as meetings, tokens
from services.notify import DEMO_CHANNEL, DEMO_ID_PREFIX

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- settings of the demo

VERSIONS = ("standard", "video")
SEEDED_COUNT = 11            # made-up people; with the visitor 12 = two Circles of 6
GROUP_SIZE = 6
ROUND_MINUTES = 120          # each round; the time machine moves it, nothing waits two hours
CHECKIN_MINUTES = 60
MAX_PARTICIPANTS = 20
SIGNUP_LEAD = timedelta(days=15)     # the sign-up happens this long before the start (so 2 weeks of reminders are ahead)
PURGE_AFTER = timedelta(hours=24)
MAX_LIVE_DEMOS = 30                  # all demos not yet purged
NAME_MAX = 40
ARRIVALS_WANTED = 2                  # ideas that arrive from others after the visitor's own
ARRIVALS_STALE = timedelta(seconds=45)   # a started job that left the ideas missing this long is started again
PACE = 1.0                           # multiplies every pause of the seeded people; tests set 0
TOTAL_STEPS = 10

STAGES = ("invite", "signed_up", "checkin", "waiting", "opening", "write_idea", "rate", "pick_reps", "final", "done")
STEP_NO = {name: i + 1 for i, name in enumerate(STAGES)}
# the video version has the call as one more step, between the opening and the idea
STAGES_VIDEO = STAGES[:5] + ("call",) + STAGES[5:]
STEP_NO_VIDEO = {name: i + 1 for i, name in enumerate(STAGES_VIDEO)}
TOTAL_STEPS_VIDEO = len(STAGES_VIDEO)
VIDEO_ROUND_MINUTES = 60             # the first meeting of the video version: one hour (the default of a first meeting)


def total_steps(version: Optional[str]) -> int:
    return TOTAL_STEPS_VIDEO if version == "video" else TOTAL_STEPS

# the label shown for a message that would have gone out (notification_log kind -> words)
WOULD_HAVE_SENT = {
    "reminder_2w": "2 weeks before: a reminder email",
    "reminder_3d": "3 days before: a reminder email",
    "reminder_1d": "1 day before: a reminder email",
    "checkin_open": "1 hour before: a \"check-in is open\" message",
}
# (time left until the start after each jump, what the visitor reads while time flies)
FLIGHTS = (
    (timedelta(days=14) - timedelta(minutes=1), "Two weeks to go"),
    (timedelta(days=3) - timedelta(minutes=1), "3 days to go"),
    (timedelta(days=1) - timedelta(minutes=1), "Tomorrow"),
    (timedelta(minutes=55), "One hour to go. Check-in is open!"),
)


class DemoBusy(meetings.MeetingError):
    """Too many demos are running right now (MAX_LIVE_DEMOS)."""
    code = "demo_busy"


# ---------------------------------------------------------------- small helpers

def _now(now: Optional[datetime] = None) -> datetime:
    return meetings._now(now)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return meetings._iso(dt)


def is_demo(fractal: Fractal) -> bool:
    return meetings.is_demo(fractal)


def page_info(fractal: Fractal) -> Optional[dict]:
    """What the page templates need to add the director bar, or None for a real meeting."""
    if not is_demo(fractal):
        return None
    meta = fractal.meta or {}
    return {"slug": fractal.slug, "version": meta.get("demo_version", "standard"),
            "total": total_steps(meta.get("demo_version"))}


def _rng(fractal: Fractal, purpose: str) -> random.Random:
    """A random source that is the same for the same seed and purpose: a demo with a given seed plays out the same."""
    return random.Random(f"{(fractal.meta or {}).get('demo_seed', 0)}:{purpose}")


def _set_meta(fractal: Fractal, **values) -> None:
    """`meta` is a plain JSON column: it must be replaced, not changed in place."""
    meta = dict(fractal.meta or {})
    meta.update(values)
    fractal.meta = meta


def _theme(fractal: Fractal) -> str:
    return (fractal.meta or {}).get("demo_theme", content.DEFAULT_THEME)


_locks: Dict[int, asyncio.Lock] = {}
_TASKS: set = set()
SESSION_FACTORY = None   # tests put their own session factory here; None = the app's


def _session_factory():
    if SESSION_FACTORY is not None:
        return SESSION_FACTORY
    from infrastructure.db.session import AsyncSessionLocal
    return AsyncSessionLocal


class _DemoLock:
    """One director step (or seeded burst) per demo at a time: an asyncio lock for this process, plus a Postgres
    advisory lock on its own connection for a second process (the poller's tick uses the same idea)."""

    def __init__(self, db: AsyncSession, fractal_id: int):
        self.db, self.fid, self.conn = db, fractal_id, None

    async def __aenter__(self):
        lock = _locks.setdefault(self.fid, asyncio.Lock())
        await lock.acquire()
        self.lock = lock
        engine = getattr(self.db, "bind", None)
        if isinstance(engine, AsyncEngine):
            try:
                self.conn = await engine.connect()
                await self.conn.execute(text("SELECT pg_advisory_lock(:a, :b)"), {"a": 7102, "b": self.fid})
            except Exception:
                await self._close_conn()
                self.lock.release()
                raise
        return self

    async def _close_conn(self):
        if self.conn is not None:
            try:
                await self.conn.execute(text("SELECT pg_advisory_unlock(:a, :b)"), {"a": 7102, "b": self.fid})
                await self.conn.rollback()
            except Exception:
                await self.conn.invalidate()
            finally:
                self.conn = None

    async def __aexit__(self, *exc):
        await self._close_conn()
        self.lock.release()


def _spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return task


async def wait_idle() -> None:
    """Wait for every background burst of the seeded people (tests; a purge before shutting down)."""
    while _TASKS:
        await asyncio.gather(*list(_TASKS), return_exceptions=True)


async def _pause(seconds: float) -> None:
    if PACE > 0 and seconds > 0:
        await asyncio.sleep(seconds * PACE)


# ---------------------------------------------------------------- creating a demo

@dataclass
class CreatedDemo:
    fractal: Fractal
    invite_path: str


async def live_count(db: AsyncSession) -> int:
    flag = Fractal.meta["demo"].as_string()
    return int((await db.execute(select(func.count()).select_from(Fractal).where(flag == "true"))).scalar_one())


async def create_demo(db: AsyncSession, version: str = "standard", *, seed: Optional[int] = None,
                      now: Optional[datetime] = None) -> CreatedDemo:
    """Make a demo meeting with its made-up people. The visitor signs up afterwards (`signup_demo`)."""
    now = _now(now)
    if version not in VERSIONS:
        raise meetings.Invalid("version must be standard or video", field="version")
    if await live_count(db) >= MAX_LIVE_DEMOS:
        await purge_expired(db, now)
        if await live_count(db) >= MAX_LIVE_DEMOS:
            raise DemoBusy("Many people are trying the demo right now. Please try again in a few minutes.")
    seed = random.SystemRandom().randrange(1, 2 ** 31) if seed is None else int(seed)
    theme = content.theme()
    created = await meetings.create_meeting(
        db, name=theme["name"], description=theme["description"], start_at=now + SIGNUP_LEAD,
        round_time=VIDEO_ROUND_MINUTES if version == "video" else ROUND_MINUTES, group_size=GROUP_SIZE, min_participants=4, max_participants=MAX_PARTICIPANTS,
        checkin_minutes=CHECKIN_MINUTES,
        video=None, now=now)   # the "video" version SIMULATES the call (demo_call.html): never real Jitsi, no JWT, no wake file
    fractal = created.fractal
    _set_meta(fractal, demo=True, demo_version=version, demo_seed=seed, demo_theme=content.DEFAULT_THEME,
              demo_created=_iso(now), demo_log=[])
    await db.commit()

    people = content.pick_people(content.DEFAULT_THEME, SEEDED_COUNT, _rng(fractal, "people"))
    for person in people:
        user = User(username=person["name"], telegram_id=f"{DEMO_ID_PREFIX}{uuid4()}", other_id=f"demo:{fractal.id}",
                    prefs={"demo": True, "seeded": True, "person": person["id"], "bio": person["bio"]})
        db.add(user)
        await db.flush()
        db.add(FractalMember(fractal_id=fractal.id, user_id=user.id, status="signed_up", joined_at=now))
    await db.commit()
    await db.refresh(fractal)
    return CreatedDemo(fractal, f"/m/{fractal.slug}")


@dataclass
class DemoSignup:
    member: FractalMember
    user: User
    me_path: str


async def signup_demo(db: AsyncSession, fractal: Fractal, name: Optional[str], now: Optional[datetime] = None) -> DemoSignup:
    """The visitor signs up with a name only: no email is asked for, kept or used. One visitor per demo. The schedule is
    re-based to this moment (the start is SIGNUP_LEAD away), so the two weeks of reminders ahead are always the same."""
    now = _now(now)
    if not is_demo(fractal):
        raise meetings.NotFound("meeting not found")
    meta = fractal.meta or {}
    if meta.get("demo_player") or fractal.status not in meetings.CAN_SIGN_UP:
        raise meetings.Conflict("This demo already has a player. You can start a new one.", status=fractal.status)
    clean = meetings._clean_text(name, NAME_MAX, "name") or "Guest"
    user = User(username=clean, telegram_id=f"{DEMO_ID_PREFIX}{uuid4()}", other_id=f"demo:{fractal.id}",
                prefs={"demo": True, "player": True}, active_fractal_id=fractal.id)
    db.add(user)
    await db.flush()
    member = FractalMember(fractal_id=fractal.id, user_id=user.id, status="signed_up", joined_at=now)
    db.add(member)
    fractal.start_date = now + SIGNUP_LEAD
    await db.execute(update(FractalMember).where(FractalMember.fractal_id == fractal.id).values(joined_at=now))
    _set_meta(fractal, demo_player=user.id, demo_signed_up=_iso(now))
    await db.commit()
    await db.refresh(member)
    await db.refresh(user)
    return DemoSignup(member, user, meetings.personal_path(fractal, member))


# ---------------------------------------------------------------- the people

async def _people(db: AsyncSession, fractal: Fractal) -> Tuple[Optional[User], List[User]]:
    rows = (await db.execute(select(User).where(User.other_id == f"demo:{fractal.id}").order_by(User.id))).scalars().all()
    player = next((u for u in rows if (u.prefs or {}).get("player")), None)
    return player, [u for u in rows if (u.prefs or {}).get("seeded")]


async def _group_members(db: AsyncSession, group_id: int) -> List[int]:
    rows = await db.execute(select(GroupMember.user_id).where(GroupMember.group_id == group_id, GroupMember.left_at.is_(None))
                            .order_by(GroupMember.user_id))
    return list(rows.scalars().all())


async def _groups_of_round(db: AsyncSession, round_id: int) -> List[Group]:
    return list((await db.execute(select(Group).where(Group.round_id == round_id).order_by(Group.id))).scalars().all())


async def _last_round(db: AsyncSession, fractal: Fractal) -> Optional[Round]:
    return await get_last_round_repo(db, fractal.id)


async def _proposals(db: AsyncSession, group_id: int) -> List[Proposal]:
    return list((await db.execute(select(Proposal).where(Proposal.group_id == group_id).order_by(Proposal.id))).scalars().all())


# ---------------------------------------------------------------- what the seeded people do (real service functions)

async def _seeded_check_in(db: AsyncSession, fractal: Fractal, now: datetime) -> None:
    """Everybody made up checks in (the real check-in, so the real window rules apply). Idempotent."""
    _, seeded = await _people(db, fractal)
    ids = {u.id for u in seeded}
    for member in await meetings.members_of(db, fractal.id):
        if member.user_id in ids and member.status != "confirmed":
            await meetings.check_in(db, fractal, member, "confirm", now)


def _idea_for(fractal: Fractal, seeded: List[User], user: User) -> dict:
    """The idea a made-up person writes: fixed by the seed and the person's place in the list."""
    ideas = content.pick_proposals(_theme(fractal), len(seeded), _rng(fractal, "ideas"))
    return ideas[[u.id for u in seeded].index(user.id)]


async def _write_idea(db: AsyncSession, fractal: Fractal, seeded: List[User], user: User, group: Group, rnd: Round):
    await db.refresh(rnd)
    if rnd.status != "open":          # half time has passed: ideas are locked, a late arrival simply does not come
        return None
    have = (await db.execute(select(Proposal.id).where(
        Proposal.fractal_id == fractal.id, Proposal.creator_user_id == user.id, Proposal.group_id == group.id).limit(1))).first()
    if have is not None:
        return None
    idea = _idea_for(fractal, seeded, user)
    return await fractal_service.create_proposal(db, fractal.id, group.id, rnd.id, idea["title"], idea["body"], user.id)


async def _comment_on(db: AsyncSession, fractal: Fractal, user: User, group: Group, proposal: Proposal):
    """One comment from `user` on `proposal` (not their own, not twice). The text is picked by seed from the content."""
    if proposal.creator_user_id == user.id:
        return None
    mine = (await db.execute(select(Comment.id).where(Comment.proposal_id == proposal.id, Comment.user_id == user.id).limit(1))).first()
    if mine is not None:
        return None
    used = set((await db.execute(select(Comment.text).where(Comment.proposal_id == proposal.id))).scalars().all())
    taken = {c["id"] for c in content.theme(_theme(fractal))["comments"] if c["text"] in used}
    pick = content.pick_comments(_theme(fractal), 1, _rng(fractal, f"comment:{user.id}:{proposal.id}"), taken)
    if not pick:
        return None
    return await fractal_service.create_comment(db, proposal.id, user.id, pick[0]["text"], None, group.id)


async def _rate_everything(db: AsyncSession, fractal: Fractal, user: User, group: Group, rnd: Round) -> None:
    """`user` rates every idea of the Circle that is not theirs, and every comment that is not theirs (1 to 5 stars)."""
    rng = _rng(fractal, f"rate:{user.id}:{group.id}")
    for proposal in await _proposals(db, group.id):
        if proposal.creator_user_id == user.id:
            continue
        done = (await db.execute(select(ProposalVote.id).where(
            ProposalVote.proposal_id == proposal.id, ProposalVote.voter_user_id == user.id,
            ProposalVote.round_id == proposal.round_id).limit(1))).first()
        if done is None:
            await fractal_service.vote_proposal(db, proposal.id, user.id, rng.choice([3, 4, 4, 5, 5, 2]))
    comments = (await db.execute(select(Comment).where(Comment.group_id == group.id, Comment.user_id != user.id)
                                 .order_by(Comment.id))).scalars().all()
    for comment in comments:
        done = (await db.execute(select(CommentVote.id).where(
            CommentVote.comment_id == comment.id, CommentVote.voter_user_id == user.id).limit(1))).first()
        if done is None:
            await fractal_service.vote_comment(db, comment.id, user.id, rng.choice([3, 4, 4, 5, 5, 2]))


async def _vote_reps(db: AsyncSession, fractal: Fractal, user: User, group: Group, rnd: Round,
                     player_id: Optional[int], voter_index: int) -> None:
    """`user` gives 1st, 2nd and 3rd choice (3, 2, 1 points) to three others. In the visitor's own Circle the first three
    voters give the visitor their 1st choice and the others their 2nd, so the visitor is always among the most trusted
    three (36 points go around in a Circle of 6, so no three others can all beat 13). Elsewhere it is by seed."""
    candidates = [uid for uid in await _group_members(db, group.id) if uid != user.id]
    rng = _rng(fractal, f"reps:{user.id}:{group.id}")
    if player_id in candidates:
        rest = [uid for uid in candidates if uid != player_id]
        rng.shuffle(rest)
        points_for_player = 3 if voter_index < 3 else 2
        picks = [(player_id, points_for_player)] + list(zip(rest, [p for p in (3, 2, 1) if p != points_for_player]))
    else:
        rng.shuffle(candidates)
        picks = list(zip(candidates, (3, 2, 1)))
    for candidate, points in picks:
        await fractal_service.vote_representative_repo(db, group.id, rnd.id, user.id, candidate, points)


async def _round_activity(db: AsyncSession, fractal: Fractal, rnd: Round, *, reps: bool) -> None:
    """The made-up people of every Circle of `rnd` rate (and a few comment); with `reps` they also pick their 3."""
    player, seeded = await _people(db, fractal)
    seeded_ids = {u.id for u in seeded}
    by_id = {u.id: u for u in seeded}
    player_id = player.id if player else None
    for group in await _groups_of_round(db, rnd.id):
        members = [uid for uid in await _group_members(db, group.id) if uid in seeded_ids]
        proposals = await _proposals(db, group.id)
        for i, uid in enumerate(members[:3]):  # three comments per Circle at most, from different people, on others' ideas
            theirs = [p for p in proposals if p.creator_user_id != uid]
            if theirs:
                await _comment_on(db, fractal, by_id[uid], group, theirs[(i * 2 + 1) % len(theirs)])
        for uid in members:
            await _rate_everything(db, fractal, by_id[uid], group, rnd)
        if reps:
            for index, uid in enumerate(members):
                await _vote_reps(db, fractal, by_id[uid], group, rnd, player_id, index)


# ---------------------------------------------------------------- facts and stages

@dataclass
class Facts:
    stage: str
    group: Optional[Group] = None
    rnd: Optional[Round] = None
    my_ideas: int = 0
    others_ideas: int = 0
    cards: int = 0
    extra: dict = field(default_factory=dict)
    video: bool = False

    @property
    def number(self) -> int:
        numbers = STEP_NO_VIDEO if self.video else STEP_NO
        return numbers.get(self.stage, numbers["checkin"] if self.stage == "missed" else 1)


async def _facts(db: AsyncSession, fractal: Fractal, member: FractalMember) -> Facts:
    facts = await _stage_facts(db, fractal, member)
    facts.video = (fractal.meta or {}).get("demo_version") == "video"
    return facts


async def _stage_facts(db: AsyncSession, fractal: Fractal, member: FractalMember) -> Facts:
    meta = fractal.meta or {}
    status = fractal.status
    if status == "closed":
        return Facts("done")
    if status in ("cancelled", "postponed"):
        return Facts("missed")
    if status == "open" or status == "opening":
        group = await meetings._group_of_user(db, fractal.id, member.user_id)
        if group is None:
            return Facts("opening" if member.status == "confirmed" else "missed")
        rnd = await db.get(Round, group.round_id)
        mine = (await db.execute(select(func.count()).select_from(Proposal).where(
            Proposal.group_id == group.id, Proposal.creator_user_id == member.user_id))).scalar_one()
        others = (await db.execute(select(func.count()).select_from(Proposal).where(
            Proposal.group_id == group.id, Proposal.creator_user_id != member.user_id))).scalar_one()
        comments = (await db.execute(select(func.count()).select_from(Comment).where(Comment.group_id == group.id))).scalar_one()
        facts = Facts("rate", group, rnd, int(mine), int(others), int(mine + others + comments))
        if (group.level or 0) >= 1:
            facts.stage = "final"
        elif rnd.status == "open":
            facts.stage = "write_idea" if not mine else "rate"
            if facts.stage == "write_idea" and meta.get("demo_version") == "video" and not meta.get("demo_call_done"):
                facts.stage = "call"           # the video version starts the first meeting with the call
        else:                                  # "vote" (a closed round moves the visitor on in the same step)
            facts.stage = "pick_reps"
        return facts
    if member.status == "confirmed":           # waiting / checkin
        return Facts("opening" if meta.get("demo_opening") else "waiting")
    if member.status in ("declined", "no_show"):
        return Facts("missed")
    return Facts("checkin" if meta.get("demo_flew") else "signed_up")


def _action_for(fractal: Fractal, facts: Facts) -> Optional[str]:
    """What the single button (or the automatic step) of this stage does. None: the visitor acts on the page itself."""
    meta = fractal.meta or {}
    stage = facts.stage
    if stage == "signed_up":
        return "fly"
    if stage == "waiting":
        return "open_opening"
    if stage == "opening":
        return "start"
    if stage == "call":
        return "end_call"
    if stage == "rate":
        arrivals = meta.get("demo_arrivals") or {}
        if not arrivals.get("started"):
            return "arrivals"
        if facts.others_ideas < ARRIVALS_WANTED:
            started = meetings._parse_iso(arrivals.get("started"))
            if started is not None and _now() - started > ARRIVALS_STALE:
                return "arrivals"              # the burst got lost (restart): play what is missing
            return None
        return "half_time"
    if stage == "pick_reps":
        return "end_round"
    if stage == "final":
        if not meta.get("demo_final_activity"):
            return "final_activity"
        return "collect"
    return None


AUTO_ACTIONS = ("arrivals", "final_activity")


# ---------------------------------------------------------------- the time machine

async def _shift(db: AsyncSession, fractal: Fractal, delta: timedelta) -> None:
    """Move everything the meeting has stored in time EARLIER by `delta`: the start, when people signed up and checked in,
    when the rounds began. After that, the real clock is `delta` further along in the meeting's own life."""
    if delta <= timedelta(0):
        return
    fractal.start_date = meetings._aware(fractal.start_date) - delta
    await db.execute(update(FractalMember).where(FractalMember.fractal_id == fractal.id).values(
        joined_at=FractalMember.joined_at - delta, confirmed_at=FractalMember.confirmed_at - delta))
    await db.execute(update(Round).where(Round.fractal_id == fractal.id).values(started_at=Round.started_at - delta))
    await db.commit()
    await db.refresh(fractal)


async def _fly_to(db: AsyncSession, fractal: Fractal, time_left: timedelta, now: datetime) -> None:
    """Bring the start to `time_left` from now, then run the real schedule step for this meeting."""
    await _shift(db, fractal, (meetings._aware(fractal.start_date) - now) - time_left)
    await meetings.advance(db, fractal, now)
    await db.refresh(fractal)


async def _round_to(db: AsyncSession, fractal: Fractal, rnd: Round, fraction_done: float, now: datetime) -> None:
    """Move the round's start so that `fraction_done` (0.5 = half time, 1.0 = the end) has just passed, then run the
    real poller look at that round (half time -> "vote" and the lock; the end -> scores, promotion or the finish)."""
    await db.refresh(rnd)
    minutes = meetings.meeting_config(fractal)["round_time"]
    due = meetings._aware(rnd.started_at) + timedelta(minutes=minutes * fraction_done)
    await _shift(db, fractal, (due - now) + timedelta(seconds=1))
    await db.refresh(rnd)
    await fractal_service.check_round(db, rnd, now)
    await db.refresh(fractal)


# ---------------------------------------------------------------- the steps (what the buttons do)

async def _do_fly(db, fractal, member, facts, now) -> List[str]:
    moments = []
    for left, label in FLIGHTS:
        await _fly_to(db, fractal, left, now)
        moments.append(label)
    await _seeded_check_in(db, fractal, now)
    _set_meta(fractal, demo_flew=True)
    await db.commit()
    return moments


async def _do_open_opening(db, fractal, member, facts, now) -> List[str]:
    _set_meta(fractal, demo_opening=True)
    await db.commit()
    return []


async def _do_start(db, fractal, member, facts, now) -> List[str]:
    await _seeded_check_in(db, fractal, now)
    await _shift(db, fractal, (meetings._aware(fractal.start_date) - now) + timedelta(seconds=2))
    await meetings.advance(db, fractal, now)
    await db.refresh(fractal)
    if fractal.status != "open":
        raise meetings.Conflict("The meeting could not start. Please play again.", status=fractal.status)
    # the other Circles write their ideas right away (the visitor's own Circle waits for the visitor's idea)
    player, seeded = await _people(db, fractal)
    rnd = await _last_round(db, fractal)
    mine = await meetings._group_of_user(db, fractal.id, member.user_id)
    for group in await _groups_of_round(db, rnd.id):
        if mine is not None and group.id == mine.id:
            continue
        ids = set(await _group_members(db, group.id))
        for user in seeded:
            if user.id in ids:
                await _write_idea(db, fractal, seeded, user, group, rnd)
    return []


async def _do_end_call(db, fractal, member, facts, now) -> List[str]:
    """The visitor leaves the (simulated) call: on to writing the idea."""
    _set_meta(fractal, demo_call_done=_iso(now))
    await db.commit()
    return []


async def _do_arrivals(db, fractal, member, facts, now) -> List[str]:
    _set_meta(fractal, demo_arrivals={"started": _iso(now)})
    await db.commit()
    _spawn(_arrivals_job(fractal.id, member.user_id))
    return []


async def _do_half_time(db, fractal, member, facts, now) -> List[str]:
    rnd = facts.rnd
    await _finish_arrivals(db, fractal, member)
    await _round_activity(db, fractal, rnd, reps=False)
    await _round_to(db, fractal, rnd, 0.5, now)           # the real half time: ideas locked, round goes to "vote"
    await _round_activity(db, fractal, rnd, reps=True)
    return []


async def _do_end_round(db, fractal, member, facts, now) -> List[str]:
    rnd = facts.rnd
    await _round_activity(db, fractal, rnd, reps=True)    # picks the visitor did not wait for; the visitor's own stay
    await _round_to(db, fractal, rnd, 1.0, now)           # the real end: scores, the most trusted go on, a new Circle
    return []


async def _do_final_activity(db, fractal, member, facts, now) -> List[str]:
    _set_meta(fractal, demo_final_activity=_iso(now))
    await db.commit()
    _spawn(_final_job(fractal.id, member.user_id))
    return []


async def _do_collect(db, fractal, member, facts, now) -> List[str]:
    rnd = facts.rnd
    await _round_activity(db, fractal, rnd, reps=True)
    await _round_to(db, fractal, rnd, 1.0, now)           # the real end of the last round: the meeting is finished
    if fractal.status == "closed":
        _set_meta(fractal, demo_done=_iso(now))
        await db.commit()
    return []


_HANDLERS = {
    "fly": _do_fly, "open_opening": _do_open_opening, "start": _do_start, "end_call": _do_end_call, "arrivals": _do_arrivals,
    "half_time": _do_half_time, "end_round": _do_end_round, "final_activity": _do_final_activity, "collect": _do_collect,
}


# ---------------------------------------------------------------- bursts of activity (staggered, in the background)

async def _burst(fractal_id: int, user_id: int, make_plan) -> None:
    """Run a list of (pause seconds, async function(db)) from a session of its own, under the demo's lock."""
    try:
        async with _session_factory()() as db:
            fractal = await db.get(Fractal, fractal_id)
            if fractal is None or not is_demo(fractal):
                return
            plan = await make_plan(db, fractal, user_id)
            for pause, act in plan:
                await _pause(pause)
                async with _DemoLock(db, fractal_id):
                    await db.refresh(fractal)
                    if fractal.status not in ("open",):
                        return
                    await act(db, fractal)
    except Exception:
        logger.exception("demo burst failed for demo %s", fractal_id)


async def _arrivals_job(fractal_id: int, user_id: int) -> None:
    """Two ideas from others arrive in the visitor's Circle (a few seconds apart), with a few comments in between."""
    async def make_plan(db, fractal, uid):
        group = await meetings._group_of_user(db, fractal.id, uid)
        if group is None or (group.level or 0) != 0:
            return []
        rnd = await db.get(Round, group.round_id)
        _, seeded = await _people(db, fractal)
        ids = await _group_members(db, group.id)
        mates = [u for u in seeded if u.id in ids]
        rng = _rng(fractal, "arrivals")
        rng.shuffle(mates)
        writers, others = mates[:ARRIVALS_WANTED], mates[ARRIVALS_WANTED:]
        if len(writers) < ARRIVALS_WANTED:
            return []

        async def idea(i):
            async def act(db2, f2):
                await _write_idea(db2, f2, seeded, writers[i], group, rnd)
            return act

        def commenter(k):
            pool = others + writers
            return pool[k % len(pool)]

        async def comment(who_index, target):
            async def act(db2, f2):
                props = await _proposals(db2, group.id)
                if target == "mine":
                    chosen = next((p for p in props if p.creator_user_id == uid), None)
                else:
                    chosen = next((p for p in props if p.creator_user_id == writers[target].id), None)
                if chosen is not None:
                    await _comment_on(db2, f2, commenter(who_index), group, chosen)
            return act

        return [(3.0, await idea(0)), (1.5, await comment(0, "mine")), (3.5, await idea(1)),
                (1.5, await comment(1, 0)), (2.0, await comment(2, "mine")), (2.0, await comment(3, 1))]
    await _burst(fractal_id, user_id, make_plan)


async def _finish_arrivals(db: AsyncSession, fractal: Fractal, member: FractalMember) -> None:
    """The visitor jumps to half time before the ideas finished arriving: the missing ones are there at once.
    (The caller holds the demo's lock.)"""
    group = await meetings._group_of_user(db, fractal.id, member.user_id)
    if group is None:
        return
    rnd = await db.get(Round, group.round_id)
    _, seeded = await _people(db, fractal)
    ids = await _group_members(db, group.id)
    mates = [u for u in seeded if u.id in ids]
    rng = _rng(fractal, "arrivals")
    rng.shuffle(mates)
    for writer in mates[:ARRIVALS_WANTED]:
        await _write_idea(db, fractal, seeded, writer, group, rnd)


async def _final_job(fractal_id: int, user_id: int) -> None:
    """More happens in the last Circle while the visitor looks: ratings, then a few comments."""
    async def make_plan(db, fractal, uid):
        group = await meetings._group_of_user(db, fractal.id, uid)
        if group is None or (group.level or 0) < 1:
            return []
        rnd = await db.get(Round, group.round_id)
        _, seeded = await _people(db, fractal)
        ids = await _group_members(db, group.id)
        mates = [u for u in seeded if u.id in ids]

        def rater(user):
            async def act(db2, f2):
                await _rate_everything(db2, f2, user, group, rnd)
            return act

        def commenter(user, index):
            async def act(db2, f2):
                props = [p for p in await _proposals(db2, group.id) if p.creator_user_id != user.id]
                for k in range(len(props)):           # the first idea this person has not commented on yet
                    if await _comment_on(db2, f2, user, group, props[(index + k) % len(props)]) is not None:
                        break
            return act

        plan = []
        for i, user in enumerate(mates[:3]):
            plan.append((3.0 if i == 0 else 1.5, rater(user)))
        for i, user in enumerate(mates[:3]):
            plan.append((2.5, commenter(user, i)))
        return plan
    await _burst(fractal_id, user_id, make_plan)


# ---------------------------------------------------------------- the director's view (state) and press (step)

_TEXT = {
    "invite": ("Sign up", "This is an invite page, like the one a friend sends you. Type your name and press the button. "
                          "You do not need an email in this demo, and nothing will be sent."),
    "signed_up": ("You are signed up", "In a real meeting you get reminders in the days before it starts. "
                                       "Press the button to skip ahead two weeks."),
    "checkin": ("Check-in", "One hour to go and check-in is open. Press the big \"I'm coming\" button on this page. "
                            "Only people who check in are put in a Circle."),
    "waiting": ("You are checked in", "Everyone who is coming has checked in. Press the button to fast-forward to the start of the meeting."),
    "opening": ("The meeting starts", "Your guide says hello and explains how a Circle works. It takes less than a minute, and you can "
                                      "skip it. Then press the button to meet your Circle."),
    "call": ("Your first meeting", "Your Circle has set one hour for this first meeting. Start with the call: join it, say hello "
                                  "and meet the others. When you have said hello, leave the call and write your idea."),
    "write_idea": ("Your Circle", "You are in a small Circle with five other people. Open your Circle and write ONE idea "
                                  "for the lighthouse. One sentence is enough."),
    "rate": ("Read, rate, comment", "Your idea is in. Ideas from the others arrive now. Read them, give stars, and write "
                                    "a comment. Press the button to jump to half time."),
    "pick_reps": ("Half time", "Half time! New ideas are locked now: nobody can add one. Pick the 3 people you trust most "
                               "to speak for you (1st, 2nd and 3rd choice). Then press the button to end the round."),
    "final": ("The last Circle", "You were chosen to move on! This is the last Circle. It holds the best ideas and the "
                                 "most trusted people of all the Circles. You only read, rate and comment here, nobody "
                                 "writes new ideas. Press the button to skip to the end."),
    "done": ("That is the whole meeting", "You just saw it from start to finish."),
    "missed": ("You are not in a Circle", "You did not check in, so you are not in a Circle. A real meeting works the same "
                                         "way. Play the demo again to see the whole thing."),
}
_BUTTONS = {
    "fly": "Skip ahead 2 weeks", "open_opening": "Fast-forward to the start", "start": "Go to my Circle", "end_call": "Leave the call",
    "half_time": "Jump to half time", "end_round": "End the round", "collect": "Skip to end",
}
_VIDEO_NOTE = ("This version has a video call for your Circle. In this demo the call is only shown, not real: the other "
               "people are made up.")


async def _would_have_sent(db: AsyncSession, fractal: Fractal, user_id: int) -> List[str]:
    kinds = (await db.execute(select(NotificationLog.kind).where(
        NotificationLog.fractal_id == fractal.id, NotificationLog.user_id == user_id,
        NotificationLog.channel == DEMO_CHANNEL).order_by(NotificationLog.id))).scalars().all()
    return [WOULD_HAVE_SENT[k] for k in kinds if k in WOULD_HAVE_SENT]


def invite_state(fractal: Fractal) -> dict:
    """What the bar says on the invite page (before anybody signed up; no token yet)."""
    title, text = _TEXT["invite"]
    return {"ok": True, "demo": True, "version": (fractal.meta or {}).get("demo_version", "standard"),
            "step": 1, "total": total_steps((fractal.meta or {}).get("demo_version")), "stage": "invite", "title": title, "text": text, "button": None, "auto": None,
            "signed_up": bool((fractal.meta or {}).get("demo_player"))}


async def director_state(db: AsyncSession, fractal: Fractal, member: FractalMember, now: Optional[datetime] = None) -> dict:
    """Where the visitor is in the script and what the one button does. Derived from the facts in the database."""
    now = _now(now)
    await db.refresh(fractal)
    await db.refresh(member)
    facts = await _facts(db, fractal, member)
    meta = fractal.meta or {}
    version = meta.get("demo_version", "standard")
    action = _action_for(fractal, facts)
    title, text = _TEXT[facts.stage]
    user = await db.get(User, member.user_id)
    state = {
        "ok": True, "demo": True, "version": version, "stage": facts.stage, "step": facts.number, "total": total_steps(version),
        "title": title, "text": text, "action": action,
        "auto": action if action in AUTO_ACTIONS else None,
        "button": {"label": _BUTTONS[action], "action": action} if action in _BUTTONS else None,
        "pending": False,
        "me_path": meetings.personal_path(fractal, member),
        "circle_path": f"/app?fractal_id={fractal.id}&demo=1" if facts.group is not None else None,
        "call_path": (f"/demo/{fractal.slug}/call/{tokens.member_token(member.id)}"
                      if version == "video" and facts.group is not None and facts.stage != "done" else None),
        "web_id": user.telegram_id if facts.group is not None else None,
        "fractal_id": fractal.id,
        "cards": f"{facts.group.id}:{facts.cards}:{facts.rnd.status}" if facts.group is not None and facts.rnd is not None else "",
        "server_time": _iso(now),
        "links": [],
    }
    if facts.stage in ("write_idea", "rate", "pick_reps", "final") and version == "video":
        state["video_note"] = _VIDEO_NOTE
    if facts.stage == "call":
        state["call_text"] = ("You are in the call. Say hello: the others are made up, and there is no sound or camera. "
                              "When you are ready, press the button to leave and write your idea.")
    if facts.stage == "rate":
        have = facts.others_ideas
        if action is None or action in AUTO_ACTIONS:
            state["pending"] = have < ARRIVALS_WANTED
            state["text"] = ("Your idea is in. Ideas from the others are on their way: " f"{have} of {ARRIVALS_WANTED} so far. "
                             "Read, give stars and write a comment while you wait.")
    if facts.stage == "checkin":        # shown once: the check-in step; "checked in" does not repeat them
        state["reminders"] = await _would_have_sent(db, fractal, member.user_id)
    if facts.stage == "opening":
        state["opening"] = _opening(fractal)
    if facts.stage == "done":
        state["summary"] = list(content.theme(_theme(fractal))["summary"])
        state["links"] = [{"label": "Make your own meeting", "href": "/m/new", "primary": True},
                          {"label": "Play again", "href": "/demo"}]
        state["result_path"] = f"/api/v1/fractals/{fractal.id}/tree_view"
    if facts.stage == "missed":
        state["links"] = [{"label": "Play again", "href": "/demo", "primary": True}]
    if facts.stage in ("write_idea", "rate", "pick_reps", "final", "done") and facts.group is not None:
        state["circle_label"] = "Open my Circle" if facts.stage != "done" else "See the result"
    return state


_STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
SEATS = 6   # the tiles the call's choreography (static/demo/choreography.json) has parts for; more people share them


def static_url(path: str) -> str:
    """`/static/<path>?v=<mtime>`: a long-lived cache entry that is dropped when the file changes."""
    try:
        version = int(os.path.getmtime(os.path.join(_STATIC, path)))
    except OSError:
        version = 0
    return f"/static/{path}?v={version}"


_cues_cache: Dict[str, object] = {}


def opening_cues() -> Optional[dict]:
    """static/demo/opening.json (made by scripts/make_demo_narration.py): the voice file, how long it is, the timed
    captions and the puppet's moods. None when the file is missing or unreadable: the opening then falls back to the
    plain captions of the content file, read on a timer, with no voice."""
    path = os.path.join(_STATIC, "demo", "opening.json")
    try:
        stamp = os.path.getmtime(path)
        if _cues_cache.get("stamp") != stamp:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            ok = (isinstance(data.get("captions"), list) and data["captions"] and isinstance(data.get("moods"), list)
                  and isinstance(data.get("seconds"), (int, float)) and isinstance(data.get("audio"), str))
            _cues_cache.update(stamp=stamp, data=data if ok else None)
        return _cues_cache.get("data")        # type: ignore[return-value]
    except (OSError, ValueError):
        return None


async def call_info(db: AsyncSession, fractal: Fractal, member: FractalMember) -> Optional[dict]:
    """What the simulated call screen (templates/demo_call.html, static/demo_call.js) needs: who is in the visitor's
    Circle, and where the puppet pack and the choreography are. None when the visitor has no Circle yet or this is the
    standard version. `people[i].seat` says which part of the choreography that tile plays. Names are plain text here;
    the template escapes them and the script only ever uses textContent."""
    if (fractal.meta or {}).get("demo_version") != "video":
        return None
    group = await meetings._group_of_user(db, fractal.id, member.user_id)
    if group is None:
        return None
    ids = [uid for uid in await _group_members(db, group.id) if uid != member.user_id]
    names = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()}
    you = await db.get(User, member.user_id)
    others = [names[i] for i in ids if i in names]
    return {"you": meetings._first_name(you),
            "people": [{"name": meetings._first_name(u), "bio": (u.prefs or {}).get("bio", ""), "seat": n % SEATS}
                       for n, u in enumerate(others)],
            "circle_number": (await meetings.circle_number_of(db, fractal, member.user_id) or {}).get("circle_number"),
            "choreography": static_url("demo/choreography.json"),
            "player": static_url("puppet/avatar.js"),
            "pack": "/static/puppet/puppet"}


def _opening(fractal: Fractal) -> dict:
    """The opening the visitor sees after pressing "Start the meeting" (static/demo_director.js FMDemo.renderOpening draws it
    into #demo-opening): the puppet speaks the narration (a voice file, drawn mouth follows its loudness), with timed
    captions. `captions` (plain strings) is the fallback when the voice or the timed cues are missing. Both versions use it."""
    opening = content.theme(_theme(fractal))["opening"]
    data = {"title": opening["title"], "text": opening["text"], "captions": list(opening["captions"]),
            "version": (fractal.meta or {}).get("demo_version", "standard"), "audio": None, "seconds": None, "cues": None,
            "pack": "/static/puppet/puppet", "player": static_url("puppet/avatar.js")}
    cues = opening_cues()
    if cues is not None and os.path.exists(os.path.join(_STATIC, "demo", os.path.basename(cues["audio"]))):
        data.update(audio=static_url("demo/" + os.path.basename(cues["audio"])), seconds=cues["seconds"],
                    cues={"captions": cues["captions"], "moods": cues["moods"]})
    return data


async def step(db: AsyncSession, fractal: Fractal, member: FractalMember, from_step: int, action: str,
               now: Optional[datetime] = None) -> dict:
    """Press the button of step `from_step` (action `action`). Does something only when the visitor really is at that step and
    the action is what that step does now; otherwise nothing changes (a second press, an old tab, a wrong request).
    Returns the state, plus `applied` and, after time flew, `moments` (what to say while it does)."""
    now = _now(now)
    if not is_demo(fractal):
        raise meetings.NotFound("meeting not found")
    moments: List[str] = []
    applied = False
    async with _DemoLock(db, fractal.id):
        await db.refresh(fractal)
        await db.refresh(member)
        facts = await _facts(db, fractal, member)
        expected = _action_for(fractal, facts)
        if expected is not None and from_step == facts.number and action == expected and expected in _HANDLERS:
            moments = await _HANDLERS[expected](db, fractal, member, facts, now) or []
            applied = True
            log = list((fractal.meta or {}).get("demo_log") or [])[-30:]
            log.append({"at": _iso(now), "step": facts.number, "action": expected})
            _set_meta(fractal, demo_log=log)
            await db.commit()
    state = await director_state(db, fractal, member, now)
    state["applied"] = applied
    if moments:
        state["moments"] = moments
    return state


# ---------------------------------------------------------------- removing a demo

async def _count(db: AsyncSession, query) -> int:
    return int((await db.execute(query)).scalar_one())


async def purge_demo(db: AsyncSession, fractal_id: int) -> dict:
    """Delete one demo and everything that belongs to it: its made-up people and the visitor, memberships, Circles, rounds,
    ideas, comments, votes, saved round trees, notification records. Refuses (returns {}) for anything that is not a demo.
    Returns how many rows each table lost. Safe to call twice."""
    fractal = await db.get(Fractal, fractal_id)
    if fractal is None or not is_demo(fractal):
        return {}
    uid_q = select(User.id).where(User.other_id == f"demo:{fractal_id}")
    gid_q = select(Group.id).where(Group.fractal_id == fractal_id)
    pid_q = select(Proposal.id).where((Proposal.fractal_id == fractal_id) | Proposal.group_id.in_(gid_q))
    cid_q = select(Comment.id).where(Comment.proposal_id.in_(pid_q) | Comment.group_id.in_(gid_q))
    steps = [
        ("comment_votes", delete(CommentVote).where(CommentVote.comment_id.in_(cid_q) | CommentVote.voter_user_id.in_(uid_q))),
        ("comments", delete(Comment).where(Comment.id.in_(cid_q))),
        ("proposal_votes", delete(ProposalVote).where(ProposalVote.proposal_id.in_(pid_q) | ProposalVote.voter_user_id.in_(uid_q))),
        ("proposals", delete(Proposal).where(Proposal.id.in_(pid_q))),
        ("representative_votes", delete(RepresentativeVote).where(RepresentativeVote.group_id.in_(gid_q))),
        ("representative_selection", delete(RepresentativeSelection).where(RepresentativeSelection.group_id.in_(gid_q))),
        ("queue_items", delete(QueueItem).where(QueueItem.group_id.in_(gid_q) | QueueItem.user_id.in_(uid_q))),
        ("group_members", delete(GroupMember).where(GroupMember.group_id.in_(gid_q))),
        ("round_trees", delete(RoundTree).where(RoundTree.fractal_id == fractal_id)),
        ("groups", delete(Group).where(Group.fractal_id == fractal_id)),
        ("rounds", delete(Round).where(Round.fractal_id == fractal_id)),
        ("notification_log", delete(NotificationLog).where(NotificationLog.fractal_id == fractal_id)),
        ("help_requests", delete(HelpRequest).where(HelpRequest.fractal_id == fractal_id)),
        ("fractal_members", delete(FractalMember).where(FractalMember.fractal_id == fractal_id)),
        ("contacts", delete(Contact).where(Contact.user_id.in_(uid_q))),
        ("fractals", delete(Fractal).where(Fractal.id == fractal_id)),
        ("users", delete(User).where(User.other_id == f"demo:{fractal_id}")),
    ]
    removed: Dict[str, int] = {}
    try:
        for name, statement in steps:
            result = await db.execute(statement)
            removed[name] = result.rowcount or 0
        await db.commit()
    except Exception:
        await db.rollback()
        raise
    _locks.pop(fractal_id, None)
    return removed


async def purge_expired(db: AsyncSession, now: Optional[datetime] = None) -> int:
    """Remove every demo older than PURGE_AFTER (the poller calls this every tick). Returns how many were removed."""
    now = _now(now)
    flag = Fractal.meta["demo"].as_string()
    rows = (await db.execute(select(Fractal.id, Fractal.meta, Fractal.created_at).where(flag == "true"))).all()
    removed = 0
    for fractal_id, meta, created_at in rows:
        made = meetings._parse_iso((meta or {}).get("demo_created")) or meetings._aware(created_at)
        if made is not None and now - made >= PURGE_AFTER:
            try:
                if await purge_demo(db, fractal_id):
                    removed += 1
            except Exception:
                logger.exception("could not purge demo %s", fractal_id)
    return removed
