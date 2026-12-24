# app/services/guidance.py
"""The guided banner: what should this person do next?

Two parts, kept apart so the logic lives in one tested place:

  * `guide(state, now)`   PURE. Takes a `GuideState` (plain facts) and returns the banner:
                          one sentence, one button, progress, time left. No database, no clock
                          unless `now` is passed. Unit-tested for every step in tests/test_guidance.py.
  * `load_state(db, ...)` reads the facts from the database (round status, proposals, ratings,
                          representative picks, promotion) into a GuideState.

The dashboard (Telegram Mini App and web) polls `GET /api/v1/guidance?user_id=&fractal_id=`
(routers/guidance_router.py) and only draws the answer (static/guide_banner.js).

Steps (`step` in the answer):
    none          nothing to say (not a member, not in a Circle, no data)
    waiting       the meeting has not started
    opening       the opening video is running (watch it on your meeting page)
    write_idea    first half of round 1: write one idea (this also covers "introduce yourself")
    promoted      you were chosen to go on: a new round with the best ideas of earlier Circles
    final         you are in the LAST Circle (a later round with one single Circle): information only, nobody
                  writes ideas here; rating, comments and the pick of the most trusted people go on until time is up
    rate          read and rate other people's ideas and comments, progress "4 of 7"
    wait_more     your idea is in and everything so far is rated; more ideas may still arrive
    pick_reps     pick 3 people who speak for you: 1st choice, 2nd, 3rd
    done          you are done for this round; wait for it to end
    between       your Circle's round is over and the meeting goes on without you; check back
    over          the meeting is over: see the result

What happens when someone skips (checked in the scoring code, services/fractal_service.py):
rating is never enforced. The round closes on time whatever is rated. Ideas you did not rate get no
points from you, comments you did not rate count for nothing from you, and a Circle's three
representatives are chosen from the picks that were made; with no picks the tie-break decides.
The wording below says exactly that and nothing stronger.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from services import video as video_mod
from infrastructure.models import (
    Comment, CommentVote, Fractal, FractalMember, Group, GroupMember, Proposal, ProposalVote,
    RepresentativeVote, Round, User,
)

STEPS = ("none", "waiting", "opening", "write_idea", "promoted", "final", "rate", "wait_more", "pick_reps",
         "done", "between", "over")
REPS_WANTED = 3
PICK_WORDS = ("1st choice", "2nd choice", "3rd choice")

SKIP_NOTE = "If you skip one, it just gets no rating from you. The round still ends on time."


@dataclass(frozen=True)
class GuideState:
    """Plain facts about one person in one fractal. All counts are for the person's current Circle."""
    fractal_status: Optional[str] = None     # waiting | checkin | opening | open | closed | cancelled | postponed
    is_member: bool = False                  # signed up / checked in / in a Circle
    in_circle: bool = False
    round_status: Optional[str] = None       # open | vote | closed (the status of the person's Circle's round)
    level: int = 0                           # 0 = first round
    round_ends_at: Optional[datetime] = None
    has_proposal: bool = False               # wrote at least one idea in this Circle
    rated: int = 0                           # others' ideas + comments already rated
    rate_total: int = 0                      # others' ideas + comments in this Circle
    rep_picks: int = 0                       # how many of the 1st/2nd/3rd choices are given (0-3)
    rep_needed: int = REPS_WANTED            # min(3, other people in the Circle)
    is_meeting: bool = False                 # created by the meeting flow (has a host to ask for help)
    last_circle: bool = False                # a later round (level > 0) with one single Circle: nothing goes on after it
    video: bool = False                      # the person's Circle has a video call in this round (the banner says where)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _answer(step: str, text: str, *, button: Optional[dict] = None, progress: Optional[dict] = None,
            state: Optional[GuideState] = None, now: Optional[datetime] = None, show_time: bool = False) -> dict:
    ends = _aware(state.round_ends_at) if state is not None and show_time else None
    return {
        "step": step,
        "text": text,
        "button": button,                    # {"label", "action"} actions: write | rate | reps | result | reload
        "progress": progress,                # {"done", "total", "label"}
        "round_ends_at": ends.isoformat() if ends else None,
        "seconds_left": max(0, int((ends - now).total_seconds())) if ends is not None and now is not None else None,
        "can_ask_help": bool(state and state.is_meeting and state.in_circle
                             and state.fractal_status == "open" and state.round_status in ("open", "vote")),
        # Only a yes/no. The banner works from a plain user_id (see routers/guidance_router.py), so it must never be
        # handed a call token or the personal link: it links to the personal page the browser already knows about.
        "video": bool(state and state.video and state.fractal_status == "open"),
    }


def _progress(done: int, total: int, noun: str = "") -> dict:
    done = max(0, min(done, total))
    return {"done": done, "total": total, "label": f"{done} of {total}" + (f" {noun}" if noun else "")}


def guide(state: GuideState, now: Optional[datetime] = None) -> dict:
    """The banner for a person. See the module docstring for the steps. Pure."""
    now = _aware(now) if now else datetime.now(timezone.utc)
    s = state
    fs = s.fractal_status

    if not s.is_member or fs in (None, "cancelled"):
        return _answer("none", "", state=s, now=now)
    if fs == "closed":
        return _answer("over", "The meeting is over. Thank you for taking part. Have a look at the result.",
                       button={"label": "See the result", "action": "result"}, state=s, now=now)
    if fs in ("waiting", "checkin", "postponed"):
        return _answer("waiting", "The meeting has not started yet. When it does, you are put in a small Circle "
                                  "and your first step shows up here.", state=s, now=now)
    if fs == "opening":
        return _answer("opening", "The opening is on. Watch it on your meeting page. Your Circle forms when it ends.",
                       state=s, now=now)
    if not s.in_circle or s.round_status is None:
        return _answer("none", "", state=s, now=now)

    # ---- the person's Circle's round has ended
    if s.round_status == "closed":
        return _answer("between", "This round has ended for your Circle. The people chosen go on to meet the "
                                  "other Circles. You can come back later to see the result.",
                       button={"label": "See the ideas", "action": "result"}, state=s, now=now)

    left = max(0, s.rate_total - s.rated)
    picks_left = max(0, s.rep_needed - s.rep_picks)
    fresh = s.rated == 0 and s.rep_picks == 0   # nothing done yet in this round

    # ---- the LAST Circle: information only. Nobody writes ideas here; reading, rating and comments carry on
    # until time is up, then the most trusted people and the best ideas are collected (the meeting is over).
    if s.last_circle and s.level > 0:
        intro = ("This is the last Circle. It holds the best ideas and the most trusted people from all the earlier "
                 "Circles, and nobody writes new ideas here. Voting and comments go on until the most trusted people "
                 "and the best ideas are collected.")
        if s.round_status == "vote" and picks_left > 0:
            return _answer("final", f"{intro} Pick {picks_left} {'person' if picks_left == 1 else 'people'} you trust most.",
                           button={"label": "Pick now", "action": "reps"},
                           progress=_progress(s.rep_picks, s.rep_needed, "picked"), state=s, now=now, show_time=True)
        if left > 0:
            return _answer("final", f"{intro} Read and rate what is left. {SKIP_NOTE}",
                           button={"label": "Read and rate", "action": "rate"},
                           progress=_progress(s.rated, s.rate_total), state=s, now=now, show_time=True)
        return _answer("final", f"{intro} You have rated everything so far: add a comment, or wait here for the result.",
                       button={"label": "Check for new comments", "action": "reload"},
                       progress=_progress(s.rated, s.rate_total) if s.rate_total else None,
                       state=s, now=now, show_time=True)

    # ---- first half of round 1: write your idea
    if s.level == 0 and s.round_status == "open" and not s.has_proposal:
        hello = "Say hello to your Circle, then click \u201cCreate Proposal\u201d below" if s.video else "Click \u201cCreate Proposal\u201d below"
        return _answer("write_idea", hello + " and write one idea. One sentence is enough.",
                       button={"label": "Write my idea", "action": "write"}, state=s, now=now, show_time=True)

    # ---- a later round: the person was chosen to go on
    if s.level > 0 and fresh:
        return _answer("promoted", "You were chosen to go on! This Circle has the best ideas from the earlier "
                                   "Circles. Read them and rate them.",
                       button={"label": "Read and rate", "action": "rate"},
                       progress=_progress(s.rated, s.rate_total) if s.rate_total else None,
                       state=s, now=now, show_time=True)

    # ---- second half ("vote"): picking the people who speak for you comes first; rating the rest can go on after
    if s.round_status == "vote" and picks_left > 0:
        words = ", ".join(PICK_WORDS[:s.rep_needed])
        if s.rep_needed >= REPS_WANTED:
            ask = f"Half time! New ideas are locked. Pick {REPS_WANTED} people who speak for you: your 1st choice, then your 2nd, then your 3rd."
        elif s.rep_needed == 1:
            ask = "Half time! New ideas are locked. Pick the person who speaks for you: tap their name."
        else:
            ask = f"Half time! New ideas are locked. Pick {s.rep_needed} people who speak for you ({words})."
        return _answer("pick_reps", ask + " If you skip this, your Circle chooses without your voice.",
                       button={"label": "Pick now", "action": "reps"},
                       progress=_progress(s.rep_picks, s.rep_needed, "picked"), state=s, now=now, show_time=True)

    # ---- read and rate (ideas first, then comments: the same order the cards come in)
    if left > 0:
        return _answer("rate", f"Read the ideas and comments and rate each one. {SKIP_NOTE}",
                       button={"label": "Next one", "action": "rate"}, progress=_progress(s.rated, s.rate_total),
                       state=s, now=now, show_time=True)

    # ---- everything so far is rated. In the first half more ideas can still arrive.
    if s.round_status == "open":
        return _answer("wait_more", "You have rated everything so far. More ideas may arrive: "
                                    "check back soon. You can also add a comment.",
                       button={"label": "Check for new ideas", "action": "reload"},
                       progress=_progress(s.rated, s.rate_total) if s.rate_total else None,
                       state=s, now=now, show_time=True)

    return _answer("done", "You are done for this round. Thank you! Wait here: when the round ends, the "
                           "people your Circle chose go on.",
                   state=s, now=now, show_time=True)


# ---------------------------------------------------------------- reading the facts

async def _member_of(db: AsyncSession, fractal_id: int, user_id: int) -> bool:
    in_meeting = (await db.execute(select(FractalMember.id).where(
        FractalMember.fractal_id == fractal_id, FractalMember.user_id == user_id,
        FractalMember.left_at.is_(None), FractalMember.status.in_(("signed_up", "confirmed"))).limit(1))).first()
    if in_meeting:
        return True
    in_circle = (await db.execute(select(GroupMember.id).join(Group, Group.id == GroupMember.group_id).where(
        Group.fractal_id == fractal_id, GroupMember.user_id == user_id).limit(1))).first()
    return in_circle is not None


async def load_state(db: AsyncSession, user_id: int, fractal_id: Optional[int] = None) -> GuideState:
    """Facts for `guide`. Without fractal_id, the person's active fractal is used.
    Unknown user / fractal, or someone who is not part of it, gives an empty state (step "none")."""
    user = await db.get(User, user_id)
    if user is None:
        return GuideState()
    fractal_id = fractal_id or user.active_fractal_id
    fractal = await db.get(Fractal, fractal_id) if fractal_id else None
    if fractal is None or not await _member_of(db, fractal.id, user_id):
        return GuideState(fractal_status=fractal.status if fractal else None)
    meta = fractal.meta or {}
    state = dict(fractal_status=fractal.status, is_member=True, is_meeting=bool(meta.get("meeting")))

    group = (await db.execute(
        select(Group).join(GroupMember, GroupMember.group_id == Group.id)
        .where(Group.fractal_id == fractal.id, GroupMember.user_id == user_id)
        .order_by(Group.level.desc(), Group.id.desc()).limit(1))).scalars().first()
    if group is None:
        return GuideState(**state)
    rnd = await db.get(Round, group.round_id)
    if rnd is None:
        return GuideState(**state)

    try:
        minutes = int(meta.get("round_time") or 0)
    except (TypeError, ValueError):
        minutes = 0
    ends = None
    if rnd.started_at and minutes > 0:
        ends = _aware(rnd.started_at) + timedelta(minutes=minutes)

    has_proposal = (await db.execute(select(Proposal.id).where(
        Proposal.group_id == group.id, Proposal.creator_user_id == user_id).limit(1))).first() is not None

    others_proposals = select(Proposal.id).where(Proposal.group_id == group.id, Proposal.creator_user_id != user_id)
    n_props = (await db.execute(select(func.count()).select_from(others_proposals.subquery()))).scalar_one()
    n_props_rated = (await db.execute(
        select(func.count()).select_from(Proposal).where(
            Proposal.group_id == group.id, Proposal.creator_user_id != user_id,
            exists().where(and_(ProposalVote.proposal_id == Proposal.id, ProposalVote.voter_user_id == user_id,
                                ProposalVote.round_id == Proposal.round_id))))).scalar_one()
    comment_filter = [Proposal.group_id == group.id, Comment.group_id == group.id, Comment.user_id != user_id]
    n_comments = (await db.execute(select(func.count()).select_from(Comment).join(
        Proposal, Comment.proposal_id == Proposal.id).where(*comment_filter))).scalar_one()
    n_comments_rated = (await db.execute(select(func.count()).select_from(Comment).join(
        Proposal, Comment.proposal_id == Proposal.id).where(
        *comment_filter,
        exists().where(and_(CommentVote.comment_id == Comment.id, CommentVote.voter_user_id == user_id))))).scalar_one()

    picks = (await db.execute(select(func.count(func.distinct(RepresentativeVote.points))).where(
        RepresentativeVote.group_id == group.id, RepresentativeVote.round_id == group.round_id,
        RepresentativeVote.voter_user_id == user_id))).scalar_one()
    others = (await db.execute(select(func.count()).select_from(GroupMember).where(
        GroupMember.group_id == group.id, GroupMember.user_id != user_id,
        GroupMember.left_at.is_(None)))).scalar_one()

    groups_in_round = (await db.execute(select(func.count()).select_from(Group).where(
        Group.round_id == group.round_id))).scalar_one()
    video_on = bool(state["is_meeting"] and video_mod.applies(meta.get("video"), group.level or 0)
                    and (ends is None or ends + video_mod.TOKEN_GRACE > datetime.now(timezone.utc)))
    return GuideState(
        **state, video=video_on, in_circle=True, last_circle=bool((group.level or 0) > 0 and groups_in_round == 1), round_status=rnd.status, level=group.level or 0, round_ends_at=ends,
        has_proposal=has_proposal, rated=n_props_rated + n_comments_rated, rate_total=n_props + n_comments,
        rep_picks=int(picks), rep_needed=max(0, min(REPS_WANTED, others)),
    )
