#~~~{"id":"70524","variant":"standard","title":"Async Fractal Service Layer"} 
# app/services/fractal_service.py
from typing import List, Optional, Dict
from datetime import datetime, timezone
from config.settings import settings
from fastapi.websockets import WebSocketState
from contextlib import asynccontextmanager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from states import connected_clients
from datetime import datetime, timedelta
import asyncio
from html import escape as html_escape


from repositories.fractal_repos import (
    close_round_repo,
    get_last_group_repo,
    get_rep_votes_for_round_repo,
    save_rep_vote_repo,
    get_representatives_for_group_repo,
    get_user_rep_points_repo,
    get_votes_for_group_comments_repo,
    get_votes_for_group_proposals_repo,
    set_round_status_repo,
    get_user_by_telegram_id_repo,
    create_user_repo,
    get_user_repo,
    create_fractal_repo,
    add_fractal_member_repo,
    get_active_fractal_members_repo,
    get_confirmed_fractal_members_repo,
    create_round_repo,
    create_group_repo,
    add_group_member_repo,
    get_group_members_repo,
    add_proposal_repo,
    add_comment_repo,
    vote_proposal_repo,
    vote_comment_repo,
    get_proposals_for_group_repo,
    get_comments_for_proposal_repo,
    get_top_proposals_repo,
    close_last_round_repo,
    save_proposal_score_repo,
    save_comment_score_repo,
    get_groups_for_round_repo,
    vote_representative_repo,
    get_votes_for_comment_repo,
    get_votes_for_proposal_repo,
    get_round_repo,
    get_fractal_repo,
    get_group_repo,
    get_group_member_repo,
    set_active_fractal_repo,
    get_user_info_by_telegram_id_repo,
    create_user_repo,
    get_fractal_member_repo,
    get_fractal_members_repo,
    get_fractal_from_name_or_id_repo,
    get_next_card_repo,
    get_all_cards_repo,
    get_last_round_repo,
    close_fractal_repo,
    open_fractal_repo,
    get_waiting_fractals_repo,
    get_open_fractals_repo,
    get_or_build_round_tree_repo,
    save_round_tree_repo,
    get_all_rounds_for_fractal_repo,
    get_fractals_repo,
    get_open_rounds_repo,
    get_winning_proposal_telegram_repo

)
from domain import fractal_logic as domain
from services.fractal_service_tree import build_fractal_tree

from typing import Iterable, Protocol
from sqlalchemy.ext.asyncio import AsyncSession

from telegram.service import send_message_to_telegram_users, send_button_to_telegram_users

class HasUserId(Protocol):
    user_id: int


# Wrapper

def _fractal_int_setting(fractal, key: str, default: int, minimum: int = 1) -> int:
    """A numeric fractal setting. create_fractal stores settings in `meta`;
    the `settings` column is checked first for older fractals."""
    for source in (fractal.settings or {}, fractal.meta or {}):
        try:
            value = int(source.get(key) or 0)
        except (TypeError, ValueError):
            value = 0
        if value >= minimum:
            return value
    return default


def fractal_group_size(fractal) -> int:
    """Circle size."""
    return _fractal_int_setting(fractal, "group_size", settings.GROUP_SIZE_DEFAULT, minimum=2)


def fractal_promoted_count(fractal) -> int:
    """How many top proposals a Circle's representative carries to the next round."""
    return _fractal_int_setting(fractal, "proposals_per_user", settings.PROPOSALS_PER_USER_DEFAULT)


async def create_fractal(
    db: AsyncSession,
    name: str,
    description: str,
    start_date: datetime,
    status: Optional[str] = "waiting",
    settings: Optional[dict] = None
):
    """
    Create a new Fractal in the repo
    """
    return await create_fractal_repo(
        db,
        name,
        description,
        start_date,
        status,
        settings)

async def get_group_members(db: AsyncSession, group_id: int):
    """
    Returns a list of GroupMember objects for the given group_id.
    """
    return await get_group_members_repo(db, group_id)

async def create_user(db: AsyncSession, user_info: Dict):
    return await create_user_repo(db, user_info)


class MeetingManagedError(ValueError):
    """The fractal is a new-flow meeting (meta["meeting"]): people join it through the invite
    page (sign-up and check-in), the host runs it from the host page and the poller moves it on.
    The old unauthenticated routes (join, start, close, promote) refuse it with this error.
    `invite_path` is the page to send people to ("/m/<slug>")."""

    def __init__(self, message: str, invite_path: Optional[str] = None):
        super().__init__(message)
        self.invite_path = invite_path


def is_meeting_fractal(fractal) -> bool:
    return bool(fractal is not None and (fractal.meta or {}).get("meeting"))


class ProposalsLocked(ValueError):
    """New ideas can only be written in the first half of the first round of a meeting (the ideas are
    locked at half time, and later Circles only read and rate the ideas that moved up)."""


async def refuse_late_proposal(db: AsyncSession, fractal_id, round_id) -> None:
    """Raise ProposalsLocked for a new-flow meeting whose round is no longer the open first round.
    Old fractals (no meta["meeting"]) are never refused here. The dashboard already hides the button;
    this makes the server say no as well."""
    fractal = await get_fractal_repo(db, int(fractal_id))
    if not is_meeting_fractal(fractal):
        return
    rnd = await get_round_repo(db, int(round_id)) if round_id is not None else None
    if rnd is not None and (rnd.status != "open" or (rnd.level or 0) > 0):
        raise ProposalsLocked("New ideas are locked: ideas can only be written in the first half of the first round.")


def refuse_if_meeting(fractal, action: str = "join") -> None:
    """Raise MeetingManagedError for a new-flow meeting (see above); no-op for old fractals."""
    if not is_meeting_fractal(fractal):
        return
    path = f"/m/{fractal.slug}" if getattr(fractal, "slug", None) else None
    if action == "join":
        raise MeetingManagedError(
            "This meeting uses sign-up and check-in. Please sign up on its invite page"
            + (f": {path}" if path else "."), path)
    raise MeetingManagedError(
        "This meeting is run by its host and the schedule. It cannot be started, closed or moved on from here.",
        path)


async def refuse_if_meeting_id(db: AsyncSession, fractal_id, action: str = "run") -> None:
    """Same as refuse_if_meeting, looking the fractal up first (unknown ids are left to the caller)."""
    try:
        fractal = await get_fractal_repo(db, int(fractal_id))
    except (TypeError, ValueError):
        return
    refuse_if_meeting(fractal, action)


async def join_fractal(db: AsyncSession, user_info: Dict, fractal_id: int):
    """
    Service: Join user to fractal with business validation.
    Raises ValueError for business rule violations.

    New-flow meetings (meta["meeting"]) cannot be joined here: that would skip sign-up and
    check-in. Someone who is already a member of one may still open it (it becomes their
    active fractal, like "Open my Circle" needs); everyone else gets MeetingManagedError.
    """
    # 1. Get fractal via REPO
    fractal = await get_fractal_repo(db, fractal_id)
    if not fractal:
        raise ValueError("Fractal not found")

    if is_meeting_fractal(fractal):
        member_user = None
        if user_info.get("telegram_id"):
            member_user = await get_user_by_telegram_id(db, user_info["telegram_id"])
        if member_user is not None:
            membership = await get_fractal_member_repo(db, fractal_id, member_user.id)
            if membership is not None and membership.left_at is None:
                await set_active_fractal_repo(db, member_user.id, fractal_id)
                raise ValueError("User is already a member of this fractal")
        refuse_if_meeting(fractal, "join")

    if fractal.status != "waiting":
        raise ValueError(f"Fractal is not open for joining (status: {fractal.status})")
    
    # 2. Get or create user
    telegram_id = user_info.get("telegram_id")
    if not telegram_id:
        raise ValueError("telegram_id required")
    
    user = await get_user_by_telegram_id(db, telegram_id)
    if not user:
        user = await create_user(db, user_info)
    
    # 3. Check membership via REPO
    existing_member = await get_fractal_member_repo(db, fractal_id, user.id)
    if existing_member:
        await set_active_fractal_repo(db, user.id, fractal_id)
        raise ValueError("User is already a member of this fractal")
    
    # 4. Execute operations
#    print ("added user:", telegram_id)
#    print ("active fractal:", fractal_id)

    await add_fractal_member_repo(db, fractal_id, user.id)
    await set_active_fractal_repo(db, user.id, fractal_id)



    return user

async def start_fractal(
    db: AsyncSession,
    fractal_id: int,
    members: Optional[List] = None,
    now: Optional[datetime] = None,
    legacy_notify: bool = True,
):
    """
    Mark fractal active and start first round.

    members: the FractalMember rows to sort into Circles. Without it, the confirmed
    members are used (for fractals made before check-in existed that is everyone).
    now: start time of the round (tests); default is the real clock.
    legacy_notify: send the old "has started" Telegram/web messages. The meeting
    flow passes False and sends its own `started` message (services/meeting_service).
    """
    if members is None:
        members = await get_confirmed_fractal_members_repo(db, fractal_id)
    round_0 = await start_round(db, fractal_id, level=0, members=members, now=now)
    fractal = await get_fractal_repo(db, fractal_id)
    # 1️⃣ Notify all members that the fractal/round has started
    print ("🚀 Your fractal has started!")


    groups = await get_groups_for_round(db, round_0.id)
    print(f"Found {len(groups)} groups")
    group_members_map = {}
    total_members = 0

    for g in groups:
        members = await get_group_members(db, g.id)
        member_ids = [m.user_id for m in members]
        group_members_map[g.id] = member_ids
        total_members += len(member_ids)
        print(f"Group {g.id} members: {member_ids}")

    # Add member/group stats to message
    RATING_NOTE = ("Rate the other ideas and comments as you go: the progress is shown at the top of the app. "
                   "If you skip one, it just gets no rating from you. The round still ends on time.")
    text = (
        f"🚀 Fractal '{fractal.name}' has started!\n\n"
        f"👥 The fractal has {total_members} members in {len(groups)} groups\n\n"
        f"💬 You can chat with your group members in this private telegram chat.\n\n"
        f"📝 You can write and vote on proposals in the Fractal App!\n\n"
        f"⭐ {RATING_NOTE}"
    )

    if legacy_notify:
        await send_button_to_fractal_members(db, text, "Fractal App", fractal_id)
        text = (f"🚀 Fractal '{html_escape(fractal.name or '')}' has started!<p>👥 The fractal has {total_members} members in {len(groups)} groups"
                f"<p>💬 You can chat with your group members in the Fractal Circle Bot private chat. Try writing 'Hi!'"
                f"<p>📝 You can write and vote on proposals here in the Fractal App!<p>⭐ {RATING_NOTE}")
        await send_message_to_fractal_web_app_members(db, fractal_id, text, "start")
    await open_fractal_repo(db, fractal_id)
    return round_0

async def send_message_to_members(
    db: AsyncSession,
    members: Iterable[HasUserId],
    text: str,
) -> None:
    """
    Given any member objects with .user_id (FractalMember, GroupMember, etc.),
    resolve Users and send them a Telegram message.
    """
    telegram_ids: list[int] = []

    for member in members:
        user = await get_user(db, member.user_id)
        if not user or not user.telegram_id:
            continue
        try:
            telegram_ids.append(int(user.telegram_id))
        except ValueError:
            continue

#    import os
#    text += f" [PID {os.getpid()}]"

    if telegram_ids:
        await send_message_to_telegram_users(telegram_ids, text)

async def send_button_to_members(
    db: AsyncSession,
    members: Iterable[HasUserId],
    text: str,
    button,
    fractal_id,
    data
) -> None:
    """
    Given any member objects with .user_id (FractalMember, GroupMember, etc.),
    resolve Users and send them a Telegram message.
    """
    telegram_ids: list[int] = []

    for member in members:
        user = await get_user(db, member.user_id)
        if not user or not user.telegram_id:
            continue
        try:
            telegram_ids.append(int(user.telegram_id))
        except ValueError:
            continue

 #   import os
 #   text += f" [PID {os.getpid()}]"


    if telegram_ids:
        await send_button_to_telegram_users(telegram_ids, text, button, fractal_id, data)


async def send_message_to_web_app_members(
    db: AsyncSession,
    members: Iterable[HasUserId],
    text: str,
    type: str,
) -> None:
    

    """
    Given any member objects with .user_id (FractalMember, GroupMember, etc.),
    resolve Users and send them a Telegram message.
    """
    telegram_ids: list[int] = []

    for member in members:
        user = await get_user(db, member.user_id)
        if not user or not user.telegram_id:
            continue
        try:
            telegram_ids.append(int(user.telegram_id))
        except ValueError:
            continue

 #   import os
 #   text += f" [PID {os.getpid()}]"

    if telegram_ids:
        await send_message_to_web_app_users(telegram_ids, text, type)


async def send_message_to_group(db: AsyncSession, group_id: int, text: str) -> None:
    members = await get_group_members_repo(db, group_id)
    await send_message_to_members(db, members, text)

async def send_button_to_group(db: AsyncSession, group_id: int, text: str, button, fractal_id, data=0) -> None:
    members = await get_group_members_repo(db, group_id)
    await send_button_to_members(db, members, text, button, fractal_id, data=0)

async def send_message_to_fractal_members(db: AsyncSession, fractal_id: int, text: str) -> None:
    members = await get_fractal_members_repo(db, fractal_id)
    await send_message_to_members(db, members, text)


async def send_message_to_web_app_group(db: AsyncSession, group_id: int, text: str, event_type="message") -> None:
    members = await get_group_members_repo(db, group_id)
    await send_message_to_web_app_members(db, members, text, event_type)

async def send_message_to_fractal_web_app_members(db: AsyncSession, fractal_id: int, text: str, event_type="message") -> None:
    members = await get_fractal_members_repo(db, fractal_id)
    await send_message_to_web_app_members(db, members, text, event_type)

async def send_button_to_fractal_members(db, text, button, fractal_id, data=0):
    members = await get_fractal_members_repo(db, fractal_id)
    telegram_ids: list[int] = []

    for member in members:
        user = await get_user(db, member.user_id)
        if not user or not user.telegram_id:
            continue
        try:
            telegram_ids.append(int(user.telegram_id))
        except ValueError:
            continue

#    print("Sending message to telegram Users")
    if telegram_ids:
        await send_button_to_telegram_users(telegram_ids, text, button, fractal_id, data)




# ----------------------------
# Round / Group Workflow
# ----------------------------

async def start_round(db: AsyncSession, fractal_id: int, level: int, members: List,
                      now: Optional[datetime] = None):
    """
    Create a round and divide users into groups.
    """
#    print("starting round")
    round_obj = await create_round_repo(db, fractal_id, level, started_at=now)

    user_ids = [m.user_id for m in members]
#    group_size = 8  # Could come from fractal settings

    fractal = await get_fractal(db, fractal_id)
    group_size = fractal_group_size(fractal)

    groups_flat = domain.divide_into_groups(user_ids, group_size)

    groups = []
    for grp_users in groups_flat:
        grp = await create_group_repo(db, fractal_id, round_obj.id, level)
#        print("crate group")

        for uid in grp_users:
            await add_group_member_repo(db, grp.id, uid)
#            print("add group member")
        groups.append(grp)
    return round_obj

async def get_groups_for_round(db: AsyncSession, round_id: int):
    return await get_groups_for_round_repo(db, round_id)

# ----------------------------
# Close Round
# ----------------------------

# =================== PROPOSAL SCORING ==========================
from collections import defaultdict

# ====================== CONFIGURATION =========================

# Top-N rank scoring configuration for proposals
MAX_RANK: int = 10
RANK_POINTS: List[int] = list(range(MAX_RANK, 0, -1))  # [10, 9, 8, ..., 1]

# Bayesian smoothing minimum votes threshold for comments
MIN_VOTES_FOR_BAYES: int = 5

async def calculate_proposal_scores_with_ties(db, group_id: int, round_obj):
    all_votes = await get_votes_for_group_proposals_repo(db, group_id)

    # Group by voter (one dict per member)
    votes_by_member = defaultdict(list)
    for v in all_votes:
        votes_by_member[v.voter_user_id].append(v)

    proposal_totals = defaultdict(float)

    for voter_user_id, votes in votes_by_member.items():
        sorted_votes = sorted(votes, key=lambda v: v.score, reverse=True)
        assigned_points = {}
        rank_index = 0

        while rank_index < len(sorted_votes) and rank_index < len(RANK_POINTS):
            current_score = sorted_votes[rank_index].score
            # Collect all proposals tied at this score
            tied_group = [v for v in sorted_votes if v.score == current_score]

            # Skip if already processed this score level
            if any(t.proposal_id in assigned_points for t in tied_group):
                rank_index += 1
                continue

            tie_count = len(tied_group)
            available_points = RANK_POINTS[rank_index : rank_index + tie_count]
            if not available_points:
                break

            avg_points = sum(available_points) / tie_count
            for t in tied_group:
                assigned_points[t.proposal_id] = avg_points

            rank_index += tie_count

        # Add this member's contribution
        for pid, pts in assigned_points.items():
            proposal_totals[pid] += pts

    # Save this round's score for every proposal in the Circle — 0 if nobody
    # voted for it — so no score from an earlier round is left standing.
    for p in await get_proposals_for_group_repo(db, group_id):
        await save_proposal_score_repo(db, p.id, round_obj.level, proposal_totals.get(p.id, 0.0))


# ===================== COMMENT SCORING =========================

async def calculate_comment_scores(db, group_id: int, round_obj):
    """
    Normalize user votes, then apply Bayesian weighted average.
    """
#    print ("get all votes")
    all_votes = await get_votes_for_group_comments_repo(db, group_id)
    if not all_votes:
        return

    votes_by_user = defaultdict(list)
    for v in all_votes:
        votes_by_user[v.voter_user_id].append(v)

    normalized_votes = []
    for voter_user_id, votes in votes_by_user.items():
        max_score = max(v.vote for v in votes) or 1
        for v in votes:
            norm_score = v.vote / max_score
            normalized_votes.append((v.comment_id, norm_score))

    # Aggregate normalized votes
    comment_totals = defaultdict(list)
    for cid, score in normalized_votes:
        comment_totals[cid].append(score)

    # Compute global average for Bayesian smoothing
    global_avg = (
        sum(sum(vals) / len(vals) for vals in comment_totals.values()) / len(comment_totals)
    )

    # Apply Bayesian weighting
    for comment_id, vals in comment_totals.items():
        n = len(vals)
        local_avg = sum(vals) / n
        adjusted = (n / (n + MIN_VOTES_FOR_BAYES)) * local_avg + (
            MIN_VOTES_FOR_BAYES / (n + MIN_VOTES_FOR_BAYES)
        ) * global_avg
        await save_comment_score_repo(db, comment_id, round_obj.level, adjusted)
 #       print ("save comment score adjusted", comment_id, adjusted)



# ===================== ROUND CLOSURE ===========================

async def close_last_round(db: AsyncSession, fractal_id: int, now: Optional[datetime] = None):
    """
    Close a round: mark it closed and calculate totals for proposals and comments.
    Saves scores per level as lists in JSONB.
    """
    round = await get_last_round_repo(db, fractal_id)
    groups = await get_groups_for_round_repo(db, round.id)
    text = f"ℹ️ Round {round.level+1} has ended!"
    for g in groups:
        await send_message_to_group(db, g.id, text)
        await send_message_to_web_app_group(db, g.id, text, "end")

    # Step 1: Mark round as closed hard
    round_obj = await close_last_round_repo(db, fractal_id)

    # Step 2: Process each group
    for group in groups:
        await calculate_proposal_scores_with_ties(db, group.id, round_obj)
        await calculate_comment_scores(db, group.id, round_obj)

    # Re-snapshot the round now that it has scores (before promotion moves proposals)
    await save_round_tree_repo(db, round_obj)

    # Step 3: Promote to next round
    new_round = await promote_to_next_round(db, round_obj.id, round_obj.fractal_id, now=now)
    if new_round:
        next_groups = await get_groups_for_round(db, new_round.id)
        text = "🚀 The Next Round has started! ℹ️ You have been selected to represent your Circle!"
        for g in next_groups:
            await send_button_to_group(db, g.id, text, "Fractal App", round_obj.fractal_id)
            await send_message_to_web_app_group(db, g.id, text, "start")
        return new_round
    await close_round_repo(db, round_obj.id)

    # Step 4: End fractal if no new round
    end_text = "⚡️ The Fractal has ended!"
    await send_message_to_fractal_web_app_members(db, fractal_id, end_text, "end")
    end_text = "\n\n🚀 Open the Fractal App to see the final results."
    await send_button_to_fractal_members(db, end_text, "Fractal App", fractal_id)
    await close_fractal_repo(db, fractal_id)
    return None

# ----------------------------
# Promote to Next Round
# ----------------------------

async def promote_to_next_round(db: AsyncSession, prev_round_id: int, fractal_id: int, now: Optional[datetime] = None):
    """
    Start the next round. Each Circle's gold goes up (topped up with silvers
    and bronzes when the next level would be too small a final Circle - see
    domain.plan_promotion) and carries the Circle's top proposals with them.
    """
    print(f"\n{'🔄 PROMOTE TO NEXT ROUND' :=^60}")
    print(f"   📊 Input: prev_round_id={prev_round_id}, fractal_id={fractal_id}")

    # Step 1: Get prev groups
    prev_groups = await get_groups_for_round(db, prev_round_id)
    print(f"   📋 [STEP 1] Found {len(prev_groups)} groups in prev round")
    
    if len(prev_groups) < 2:
        print(f"   ⏭️  < 2 groups → NO NEXT ROUND")
        print(f"{'='*60}\n")
        return None

    # Step 2: Each Circle's medal holders (gold, silver, bronze)
    medals_by_group = {}
    for i, g in enumerate(prev_groups, 1):
        reps = await get_representatives_for_group_repo(db, g.id, prev_round_id)
        medals = [reps[place] for place in (1, 2, 3) if reps.get(place)]
        print(f"      Group {i}: id={g.id} medal holders: {medals}")
        if medals:
            medals_by_group[g.id] = medals

    # Step 3: Who goes up, in which Circles (golds; topped up with silvers and
    # bronzes when the golds alone would make too small a final Circle)
    fractal = await get_fractal(db, fractal_id)
    group_size = fractal_group_size(fractal)
    min_circle = _fractal_int_setting(fractal, "min_circle_size", domain.MIN_CIRCLE_DEFAULT, minimum=2)
    groups_flat, rank_sent = domain.plan_promotion(list(medals_by_group.values()), group_size, min_circle)
    if not groups_flat:
        print(f"   ⏭️  No representatives chosen → NO NEXT ROUND")
        print(f"{'='*60}\n")
        return None
    print(f"   ✓ {sum(len(g) for g in groups_flat)} going up (medals up to rank {rank_sent}), "
          f"Circle size {group_size}, min final Circle {min_circle}")

    # Step 4: Create the new round and its Circles
    prev_round_obj = await get_round_repo(db, prev_round_id)
    next_level = prev_round_obj.level + 1
    new_round = await create_round_repo(db, fractal_id, next_level, started_at=now)
    print(f"   🆕 New Rep Circle round #{new_round.id} (level {next_level})")

    rep_to_new_group = {}
    for i, grp_users in enumerate(groups_flat, 1):
        grp = await create_group_repo(db, fractal_id, new_round.id, next_level)
        for uid in grp_users:
            await add_group_member_repo(db, grp.id, uid)
            rep_to_new_group[uid] = grp
        print(f"         Rep Circle {i}: id={grp.id}, reps={grp_users}")

    # Step 5: Each Circle's top proposals go up once, with its gold
    # (or its highest medal holder that went up)
    top_count = fractal_promoted_count(fractal)
    print(f"\n   📈 Carrying top {top_count} proposals of each Circle...")
    promoted_count = 0
    for source_group_id, medals in medals_by_group.items():
        carrier = next((uid for uid in medals if uid in rep_to_new_group), None)
        if carrier is None:
            continue
        target_grp = rep_to_new_group[carrier]
        top_props = await get_top_proposals_repo(db, source_group_id, top_count)
        print(f"     Circle {source_group_id}: {len(top_props)} proposals → Rep Circle {target_grp.id} (with {carrier})")
        for p in top_props:
            p.round_id = new_round.id
            p.group_id = target_grp.id
            promoted_count += 1
        await db.flush()

    await db.commit()
    print(f"   ✅ {promoted_count} proposals carried to Rep Circles")
    print(f"   🎉 New Rep Circle round ready!")
    print(f"{'='*60}\n")
    
    return new_round

async def __promote_to_next_round(db: AsyncSession, prev_round_id: int, fractal_id: int):
    """
    Start next round: Reps form Rep Circles (1 rep → 1 Circle).
    Each Rep carries top proposals from source_group to their Rep Circle.
    """
    print(f"{'🔄 PROMOTE TO NEXT ROUND' :=^60}")
    print(f"   📊 Input: prev_round_id={prev_round_id}, fractal_id={fractal_id}")

    # Step 1: Get prev groups
    prev_groups = await get_groups_for_round(db, prev_round_id)
    print(f"   📋 [STEP 1] Found {len(prev_groups)} groups in prev round")
    
    if len(prev_groups) < 2:
        print(f"   ⏭️  < 2 groups → NO NEXT ROUND")
        print(f"{'='*60}")
        return None

    # Step 2: Gather top reps + map rep → source_group
    rep_to_source_group = {}
    for i, g in enumerate(prev_groups, 1):
        print(f"      Group {i}: id={g.id}")
        reps = await get_representatives_for_group_repo(db, g.id, prev_round_id)
        rep_id = reps.get(1)
        print(f"         Top rep: {rep_id}")
        if rep_id:
            rep_to_source_group[rep_id] = g

    unique_reps = list(rep_to_source_group.keys())
    print(f"   ✓ {len(unique_reps)} reps mapped to source groups")

    # Step 3: Create new Rep Circle round
    prev_round_obj = await get_round_repo(db, prev_round_id)
    next_level = prev_round_obj.level + 1
    new_round = await create_round_repo(db, fractal_id, next_level)
    print(f"   🆕 [STEP 3] New Rep Circle round #{new_round.id} (level {next_level})")

    # Step 4: Divide reps into Rep Circles + map rep → their SINGLE Rep Circle
    fractal = await get_fractal(db, fractal_id)
    group_size = fractal_group_size(fractal)
    print(f"   👥 [STEP 4] Rep Circle size: {group_size}")

    groups_flat = domain.divide_into_groups(unique_reps, group_size)
    rep_to_new_group = {}  # rep_id → single group_id
    
    new_groups = []
    for i, grp_users in enumerate(groups_flat, 1):
        grp = await create_group_repo(db, fractal_id, new_round.id, next_level)
        for uid in grp_users:
            await add_group_member_repo(db, grp.id, uid)
            rep_to_new_group[uid] = grp  # 1:1 mapping
        print(f"         Rep Circle {i}: id={grp.id}, reps={grp_users}")
        new_groups.append(grp)

    # Step 5: Each rep carries to THEIR Rep Circle
    top_count = fractal_promoted_count(fractal)
    print(f"   📈 [STEP 5] Reps carrying top {top_count} from source → their Rep Circle...")
    
    promoted_count = 0
    for rep_id, source_g in rep_to_source_group.items():
        target_grp = rep_to_new_group.get(rep_id)
        if not target_grp:
            print(f"     ⚠️ Rep {rep_id} missing Rep Circle")
            continue
            
        top_props = await get_top_proposals_repo(db, source_g.id, top_count)
        print(f"     Rep {rep_id}: {len(top_props)} from {source_g.id} → Rep Circle {target_grp.id}")
        
        for p in top_props:  # No j/enumerate needed (single target)
            p.round_id = new_round.id
            p.group_id = target_grp.id
            promoted_count += 1
        
        await db.flush()

    await db.commit()
    print(f"   ✅ {promoted_count} proposals carried to Rep Circles")
    print(f"   🎉 New Rep Circle round ready!")
    print(f"{'='*60}")
    
    return new_round


async def _promote_to_next_round(db: AsyncSession, prev_round_id: int, fractal_id: int):
    """
    Start next round if previous round has more than 2 groups.
    Only representatives join new groups.
    Top proposals from previous round are promoted to new round.
    """
    # Step 1: Get all groups in previous round
    prev_groups = await get_groups_for_round(db, prev_round_id)
    if len(prev_groups) < 2:
        return None  # No next round

    # Step 2: Gather representatives from each group
    rep_user_ids = []
    for g in prev_groups:
        members = await get_group_members(db, g.id)
        voter_user_ids = [m.user_id for m in members]
        reps = await get_representatives_for_group_repo(db, g.id, prev_round_id)
        rep_id = reps.get(1)

#        rep_id = await select_representative_repo(db, g.id)  # highest voted rep

        if rep_id:
            rep_user_ids.append(rep_id)

    # Step 3: Create new round
    prev_round_obj = await get_round_repo(db, prev_round_id)
    next_level = prev_round_obj.level + 1
    new_round = await create_round_repo(db, fractal_id, next_level)

    # Step 4: Divide representatives into new groups

    fractal = await get_fractal(db, fractal_id)
    group_size = fractal_group_size(fractal)

    groups_flat = domain.divide_into_groups(rep_user_ids, group_size)
    new_groups = []
    for grp_users in groups_flat:
        grp = await create_group_repo(db, fractal_id, new_round.id, next_level)
        for uid in grp_users:
            await add_group_member_repo(db, grp.id, uid)
        new_groups.append(grp)

    # Step 5: Promote top proposals from previous round
    top_count = fractal_promoted_count(fractal)

    for g_prev, grp_new in zip(prev_groups, new_groups):
        top_props = await get_top_proposals_repo(db, g_prev.id, top_count)  # g_prev.id is group_id
        for p in top_props:
            p.round_id = new_round.id
            p.group_id = grp_new.id
            await db.commit()

    return new_round


# ----------------------------
# Proposal / Comment Workflow
# ----------------------------
async def create_proposal(db: AsyncSession, fractal_id: int, group_id: int, round_id: int,
                                title: str, body: str, creator_user_id: int):
    await refuse_late_proposal(db, fractal_id, round_id)
    # send ws to group about new proposal
    await send_message_to_web_app_group(db, group_id, str(creator_user_id), "refresh")
    return await add_proposal_repo(db, fractal_id, group_id, round_id, title, body, creator_user_id)


async def create_comment(db: AsyncSession, proposal_id: int, user_id: int, text: str,
                               parent_comment_id: Optional[int] = None, group_id: Optional[int] = None):
    await send_message_to_web_app_group(db, group_id, str(user_id), "refresh")    
    return await add_comment_repo(db, proposal_id, user_id, text, parent_comment_id, group_id)


# ----------------------------
# Voting Workflow
# ----------------------------
async def vote_proposal(db: AsyncSession, proposal_id: int, voter_user_id: int, score: int):
    return await vote_proposal_repo(db, proposal_id, voter_user_id, score)


async def vote_comment(db: AsyncSession, comment_id: int, voter_user_id: int, vote: int):
    return await vote_comment_repo(db, comment_id, voter_user_id, vote)



# ----------------------------
# Fetch for Bot Layer
# ----------------------------
async def get_proposals_comments_tree(db: AsyncSession, group_id: int):
    """
    Fetch all proposals for a group with their votes and nested comments including votes.
    Returns:
        [
            {
                "proposal": Proposal,
                "votes": {"raw": List[ProposalVote], "total": int},
                "comments": [
                    {
                        "comment": Comment,
                        "votes": {"raw": List[CommentVote], "yes": int, "no": int},
                        "replies": [ ... same structure recursively ... ]
                    }
                ]
            }
        ]
    """
    proposals = await get_proposals_for_group_repo(db, group_id)
    tree_result = []

    for p in proposals:
        # Proposal votes
        proposal_votes = await get_votes_for_proposal_repo(db, p.id, p.round_id)
        total_score = sum(v.score for v in proposal_votes)
        proposal_data = {
            "proposal": p,
            "votes": {
                "raw": proposal_votes,
                "total": total_score
            },
            "comments": []
        }

        # Comments
        comments = await get_comments_for_proposal_repo(db, p.id)
        comment_map = {}
        for c in comments:
            votes = await get_votes_for_comment_repo(db, c.id)
            yes_count = sum(1 for v in votes if v.vote)
            no_count = sum(1 for v in votes if not v.vote)
            comment_map[c.id] = {
                "comment": c,
                "votes": {
                    "raw": votes,
                    "yes": yes_count,
                    "no": no_count
                },
                "replies": []
            }

        # Build tree structure
        for c in comments:
            if c.parent_comment_id and c.parent_comment_id in comment_map:
                comment_map[c.parent_comment_id]["replies"].append(comment_map[c.id])

        top_level_comments = [v for k, v in comment_map.items() if v["comment"].parent_comment_id is None]
        proposal_data["comments"] = top_level_comments

        tree_result.append(proposal_data)

    return tree_result

# ----------------------------
# Fetch for Bot Layer
# ----------------------------
async def get_proposal_comments_tree(db: AsyncSession, proposal_id: int):
    """
    Fetch proposals with nested comments and votes for a group.
    """
    result = []
    comments = await get_comments_for_proposal_repo(db, proposal_id)
    comment_dicts = [{"comment": c, "votes": c.votes} for c in comments]
    tree = domain.build_comment_tree(comment_dicts)
    result.append({"proposal": "test", "comments": tree})
    return result



# ----------------------------
# Representative Selection
# ----------------------------

#async def vote_representative(db: AsyncSession, group_id: int, voter_user_id: int, candidate_user_id: int):
#    return await vote_representative_repo(db, group_id, voter_user_id, candidate_user_id)


# app/services/representative_service.py
#async def vote_representative(db: AsyncSession, group_id: int, round_id: int, voter_id: int, candidate_id: int, points: int):
#    # Check points limit (max 5 total)
#    used_points = await get_user_rep_points_used_repo(db, group_id, round_id, voter_id)
#    if used_points + points > 5:
#        raise ValueError(f"Max 5 points total. Used: {used_points}")
    
    # Save vote
#    await save_rep_vote_repo(db, group_id, round_id, voter_id, candidate_id, points)
    
    # Recalculate live results
#    results = await calculate_rep_results(db, group_id, round_id)
#    return results

async def calculate_rep_results(db: AsyncSession, group_id: int, round_id: int):
    votes = await get_rep_votes_for_round_repo(db, group_id)
    
    scores = defaultdict(lambda: {"points": 0, "vote_count": 0})
    for vote in votes:
        scores[vote.candidate_user_id]["points"] += vote.points
        scores[vote.candidate_user_id]["vote_count"] += 1
    
    # Sort: points DESC, vote_count DESC, user_id DESC (tiebreaker)
    ranked = sorted(
        scores.items(), 
        key=lambda x: (x[1]["points"], x[1]["vote_count"], x[0]), 
        reverse=True
    )
    
    return {user_id: data for user_id, data in ranked[:3]}  # Top 3 only


# ===================== FULL FRACTAL TREE VIEW ===========================

def _flatten_comment_nodes(nodes: List[Dict]) -> List[Dict]:
    """proposal_card.html renders a flat comment list (same as the normal viewer),
    so nested replies are walked depth-first into one flat list."""
    flat = []
    for node in nodes:
        votes = node.get("votes") or []
        vote_sum = sum(v.get("vote", 0) for v in votes)
        flat.append({
            "id": node["comment_id"],
            "user_id": node["user_id"],
            "username": node.get("username") or "Unknown",
            "avatar": f"/static/img/64_{(node['user_id'] % 16) + 1}.png",
            "date": (node.get("created_at") or "")[:16].replace("T", " "),
            "message": node.get("text") or "",
            "text": node.get("text") or "",
            "vote": -1,
            "total_score": vote_sum / 10.0,
            "group_id": node.get("group_id") if node.get("group_id") is not None else "",
        })
        flat.extend(_flatten_comment_nodes(node.get("replies") or []))
    return flat


def _tree_proposal_to_card(p: Dict, round_id: int, level: int) -> Dict:
    """Adapts a build_fractal_tree() proposal node into the flat dict shape
    proposal_card.html expects (same shape _enrich_proposal_with_comments_repo produces).

    Score shown: the round's own score (the ranking points that decided it) once
    the round is scored; before that, the sum of this round's 1-10 votes.
    Snapshots from before votes had a round just sum every vote, as they did."""
    votes = p.get("votes") or []
    if any(v.get("round_id") is not None for v in votes):
        votes = [v for v in votes if v.get("round_id") == round_id]
    score = sum(v.get("score", 0) for v in votes)

    per_level = p.get("score_per_level") or []
    if level < len(per_level) and per_level[level] is not None:
        score = per_level[level]

    creator_user_id = p.get("creator_user_id") or 0
    return {
        "id": p["proposal_id"],
        "user_id": creator_user_id,
        "username": p.get("creator_username") or "Unknown",
        "avatar": f"/static/img/64_{(creator_user_id % 16) + 1}.png",
        "date": (p.get("created_at") or "")[:16].replace("T", " "),
        "title": p.get("title") or "",
        "message": p.get("body") or "",
        "tags": [],
        "vote": -1,
        "total_score": round(score),
        "comments": _flatten_comment_nodes(p.get("comments") or []),
    }


async def get_full_fractal_tree(db: AsyncSession, fractal_id: int) -> Dict:
    """Whole-fractal tree: every round, every Circle's contributions, and each
    Circle's winners (top proposal(s) + gold/silver/bronze representative).

    Winners are the proposals that actually moved on to the next round; in the
    last round, the top proposals by score."""
    fractal = await get_fractal(db, fractal_id)
    rounds = await get_all_rounds_for_fractal_repo(db, fractal_id)
    top_count = fractal_promoted_count(fractal) if fractal else settings.PROPOSALS_PER_USER_DEFAULT

    rounds_out = []
    for round_obj in rounds:
        if round_obj.status == "closed":
            round_tree = await get_or_build_round_tree_repo(db, fractal_id=fractal_id, round_id=round_obj.id)
        else:
            # Still running: build it live, don't cache a half-finished round
            round_tree = await build_fractal_tree(db, fractal_id=fractal_id, round_id=round_obj.id)
        raw_rounds = round_tree.get("rounds") or []
        groups_raw = raw_rounds[0].get("groups", []) if raw_rounds else []

        groups_out = []
        for g in groups_raw:
            members = g.get("members") or []
            member_names = {m["user_id"]: m.get("username") or f"User {m['user_id']}" for m in members}

            cards = [_tree_proposal_to_card(p, round_obj.id, round_obj.level) for p in (g.get("proposals") or [])]
            cards.sort(key=lambda c: -(c.get("total_score") or 0))

            reps = await get_representatives_for_group_repo(db, g["group_id"], round_obj.id)
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}
            representatives = [
                {"place": place, "medal": medal.get(place, ""), "user_id": uid,
                 "username": member_names.get(uid, f"User {uid}")}
                for place, uid in sorted(reps.items())
            ]

            groups_out.append({
                "group_id": g["group_id"],
                "members": members,
                "cards": cards,
                "winners": cards[:top_count],
                "representatives": representatives,
            })

        rounds_out.append({
            "round_id": round_obj.id,
            "level": round_obj.level,
            "status": round_obj.status,
            "groups": groups_out,
        })

    # Where a next round exists, the winners are what was actually carried into it.
    rounds_out.sort(key=lambda r: r["level"])
    for current, nxt in zip(rounds_out, rounds_out[1:]):
        carried = {c["id"] for g in nxt["groups"] for c in g["cards"]}
        for g in current["groups"]:
            g["winners"] = [c for c in g["cards"] if c["id"] in carried]

    return {
        "fractal_id": fractal_id,
        "fractal_name": fractal.name if fractal else None,
        "rounds": rounds_out,
    }


# Add to services/fractal_service.py:
async def get_user_by_telegram_id(db: AsyncSession, telegram_id: str):
    # Implementation using repo
    return await get_user_by_telegram_id_repo(db, telegram_id)

# Add to services/fractal_service.py:
async def get_user_info_by_telegram_id(db: AsyncSession, telegram_id: str):
    # Implementation using repo
    return await get_user_info_by_telegram_id_repo(db, telegram_id)

async def get_fractal(db: AsyncSession, fractal_id: int):
    return await get_fractal_repo(db, fractal_id)

async def get_fractal_from_name_or_id(db: AsyncSession, fractal_identifier):
    return await get_fractal_from_name_or_id_repo(db, fractal_identifier)

async def get_user(db: AsyncSession, user_id: int):
    return await get_user_repo(db, user_id)

async def get_fractal_member(db: AsyncSession, user_id: int):
    return await get_fractal_member_repo(db, user_id)


async def get_next_card(db: AsyncSession, group_id: int, current_user_id: int) -> Optional[Dict]:
    """Service: Get next unvoted card for user."""
    return await get_next_card_repo(db, group_id, current_user_id)

async def get_all_cards(db: AsyncSession, group_id: int, current_user_id: int, fractal_id: int=-1) -> Optional[Dict]:
    """Service: Get next unvoted card for user."""
    return await get_all_cards_repo(db, group_id, current_user_id, fractal_id)


async def send_message_to_web_app_users(telegram_ids: list[int], text: str, event_type="message"):
    for user_id in telegram_ids:
        if(int(user_id)>=20000 and int(user_id)<300000):
            continue
        try:
            """Call this from your bot/game logic"""
            user_id = str(user_id)
#            print(f"DEBUG: user_id type: {type(user_id)}, value: {repr(user_id)}")
#            print(f"DEBUG: connected_clients type: {type(connected_clients)}")
#            print(f"DEBUG: connected_clients keys: {list(connected_clients.keys())}")
#            print(f"DEBUG: connected_clients keys types: {[type(k) for k in connected_clients.keys()]}")
#            print(f"DEBUG: user_id in connected_clients: {user_id in connected_clients}")
            if user_id in connected_clients:
#                print ("Sent")
                event = {"type": event_type, "message": text, "timestamp": datetime.now(timezone.utc).isoformat()}
                disconnected = []
                
                for ws in connected_clients[user_id][:]:  # Copy list
                    try:
                        # ✅ CHECK IF STILL OPEN
                        if ws.client_state == WebSocketState.CONNECTED:
                            await ws.send_json(event)
                            print("✅ send success")
                        else:
                            print("⚠️ WS already closed")
                            disconnected.append(ws)
                    except Exception as e:
                        print(f"❌ send failed: {e}")
                        disconnected.append(ws)
                
                # Cleanup
                for ws in disconnected:
                    connected_clients[user_id].remove(ws)

        except Exception as e:
            print(f"Failed to send to {user_id}: {e}")


# POLL

# ----------------- POLL LOOP -----------------

from sqlalchemy.ext.asyncio import AsyncSession

async def poll_worker(async_session_maker, poll_interval: int = 60):
    print("🌀 Poll worker loop started.")
    while True:
        try:
            async with async_session_maker() as db:  # ✅ this creates AsyncSession
                assert isinstance(db, AsyncSession)
                now = datetime.now(timezone.utc)
                print(f"🔁 Poll iteration @ {now.isoformat()}")
                await check_fractals(db)
                print("✅ Poll iteration done")
        except Exception as e:
            import traceback
            print("💥 UNHANDLED poll error in poll_worker:", e)
            traceback.print_exc()
        await asyncio.sleep(poll_interval)

# ----------------- MAIN CHECK -----------------

POLLER_LOCK = (7101, 1)   # advisory lock key: one poller tick at a time, across processes


@asynccontextmanager
async def poller_lock(db: AsyncSession):
    """Yields True when this caller may run a poller tick, False when another poller (a second process, an old
    container that is still shutting down, a manual run) is in the middle of one. A Postgres advisory lock on a
    connection of its own, so it survives the commits inside the tick and is released when the tick ends, when
    the connection drops, or when the process dies. Without it, two pollers at the same instant both saw
    "time to start" and made the Circles twice (found by scripts/simulate_full.py). A session that is not bound
    to an engine (a test or dry run that joined one connection) cannot take a second connection: no lock."""
    engine = getattr(db, "bind", None)
    if not isinstance(engine, AsyncEngine):
        yield True
        return
    async with engine.connect() as lock_conn:
        got = bool((await lock_conn.execute(text("SELECT pg_try_advisory_lock(:a, :b)"),
                                            {"a": POLLER_LOCK[0], "b": POLLER_LOCK[1]})).scalar())
        try:
            yield got
        finally:
            try:
                if got:
                    await lock_conn.execute(text("SELECT pg_advisory_unlock(:a, :b)"), {"a": POLLER_LOCK[0], "b": POLLER_LOCK[1]})
                await lock_conn.rollback()
            except Exception:
                await lock_conn.invalidate()   # never hand a connection that may still hold the lock back to the pool


async def check_fractals(db: AsyncSession, now: Optional[datetime] = None):
    """One poller tick: see _check_fractals. Only one tick runs at a time; a second poller skips this minute."""
    async with poller_lock(db) as got:
        if not got:
            print("⏭️ Another poller is working on this tick: skipping")
            return
        await _check_fractals(db, now)


async def _check_fractals(db: AsyncSession, now: Optional[datetime] = None):
    """
    1. Meetings (waiting / checkin fractals): reminders, check-in, start or postpone,
       see services/meeting_service.run_schedule. Older fractals simply start when
       start_date <= now.
    2. Checks OPEN/VOTE ROUNDS for half/close times + force-closes overdue.
    Respects status changes (e.g., "vote" after half-way).

    now: injectable clock for tests. Every step is idempotent, so a second run (or a
    restart, or --reload) at the same time changes nothing.
    """
    now = now or datetime.now(timezone.utc)
    print(f"\n{'='*60}")
    print(f"🕓 [Poll @ {now.isoformat()}] Checking fractals...")
    print(f"{'='*60}")
    
    try:
        # 1. Meetings: reminders, check-in, start / postpone
        print(f"   [STEP 1] Meeting schedule...")
        from services import meeting_service  # late import: meeting_service imports this module
        await meeting_service.run_schedule(db, now)

        # 2. Check rounds
        print(f"\n   [STEP 2] Fetching open/vote rounds...")
        open_rounds = await get_open_rounds_repo(db)  # Assumes includes "vote"
        print(f"   ✓ Found {len(open_rounds)} rounds")
        
        for round_obj in open_rounds:
            await check_round(db, round_obj, now)

        # 3. Demo meetings that are more than a day old are removed (services/demo_service.py). Never raises.
        try:
            from services import demo_service  # late import: demo_service imports this module
            await demo_service.purge_expired(db, now)
        except Exception as e:
            print(f"        💥 Demo purge failed: {e}")
            try:
                await db.rollback()
            except Exception:
                pass

        print(f"\n{'='*60}")
        print(f"✅ Poll cycle complete")
        print(f"{'='*60}\n")
        
    except Exception as e:
        print(f"\n💥 CRITICAL ERROR in check_fractals: {e}")
        import traceback
        traceback.print_exc()

async def check_round(db: AsyncSession, round_obj, now: datetime):
    """One poller look at one open/vote round: close it when its time is up, or move it to "vote" at half time.
    Idempotent. (Was inline in _check_fractals; services/demo_service.py calls it for ONE meeting's round.)"""
    print(f"\n     🔍 Processing round {round_obj.id} (status={round_obj.status})...")

    try:
        fractal = await get_fractal_repo(db, round_obj.fractal_id)
        if not fractal or not fractal.meta or "round_time" not in fractal.meta:
            print(f"        ⏭️ Invalid fractal/meta, skipping")
            return

        round_time_minutes = int(fractal.meta["round_time"])
        round_duration = timedelta(minutes=round_time_minutes)
        half_duration = round_duration / 2

        round_start = round_obj.started_at
        half_way_time = round_start + half_duration
        close_time = round_start + round_duration

        print(f"        Round time: {round_time_minutes}min ({round_duration})")
        print(f"        Started: {round_start}")
        print(f"        Half-way at: {half_way_time}")
        print(f"        Close at: {close_time}")
        print(f"        Now: {now}")

        # Already closed
        if round_obj.status == "closed":
            return

        # PRIORITY 1: Close — any open/vote round past its end time, however
        # late (e.g. the server was down at close time). It is closed the
        # normal way, scored and promoted, so the fractal carries on.
        if round_obj.status in ("open", "vote") and now >= close_time:
            if fractal.status == "closed":
                # Leftover round in a finished fractal: don't score or promote
                print(f"        ⏹️ Fractal already closed - marking round closed only")
                await close_round_repo(db, round_obj.id)
                return
            late_mins = (now - close_time).total_seconds() / 60
            print(f"        🔴 CLOSING ({late_mins:.1f}min after end) - close_last_round")
            await close_last_round(db, fractal.id, now=now)
            return

        # PRIORITY 2: Half-way. State-based: an "open" round past its half-way
        # point goes to "vote" (once; also after downtime). Close was handled above.
        if round_obj.status == "open" and now >= half_way_time:
            mins_in = (now - half_way_time).total_seconds() / 60
            print(f"        🟡 HALFWAY ({mins_in:.1f}min past) - round_half_way_service")
            await round_half_way_service(db, fractal.id)  # → sets "vote"
            await db.refresh(round_obj)
            return

        # Active logging
        elapsed_mins = (now - round_start).total_seconds() / 60
        print(f"        ⏳ {round_obj.status}: {elapsed_mins:.1f}min / {round_time_minutes}min")

    except Exception as e:
        print(f"        💥 Error processing round {round_obj.id}: {e}")
        import traceback
        traceback.print_exc()


async def round_half_way_service(db, fractal_id: int):
    """
    Halfway through the round:
      - Get latest active round.
      - Notify each group with messages/buttons.
      - Mark round status as 'vote' using repo.
    """

    round = await get_last_round_repo(db, fractal_id)
    groups = await get_groups_for_round_repo(db, round.id)
    text = "ℹ️ Half of the time for this round is over. Now is the time to vote on all comments, proposals and select a group representative to continue the next round."
    for g in groups:

        await send_button_to_group(
            db=db,
            group_id=g.id,
            text=text,
            button="Fractal App",
            fractal_id=fractal_id,
        )

        await send_message_to_web_app_group(
            db=db,
            group_id=g.id,
            text=text, 
            event_type = "half_time"
        )

    await set_round_status_repo(db, round.id, "vote")

async def rep_vote_card(db: AsyncSession, user_id: int, group_id: int, fractal_id: int = -1) -> str:

 #   print("rep vote card")

    if (group_id < 0):
        group = await get_last_group_repo(db, fractal_id)
        group_id = group.id
    else:
        group = await get_group_repo(db, group_id)

    group = await get_group_repo(db, group_id)
    round = await get_round_repo(db, group.round_id)
    print("Round Status", round.status)

    if (round.status == "closed"):
        # if round is closed return the representatives total score
        reps = await get_representatives_for_group_repo(db, group_id, round.id)
        if not reps:
            members = await get_group_members(db, group_id)
            if not members:
                return "<div class='proposal-card rep-vote-card'><div class='instructions'>No members in group.</div></div>"
            

            html = [
                    "<div class='proposal-card rep-vote-card'>",
                    "<div class='instructions'>Group Members</div>",
                ]
            
            for member in members:
                user = await get_user(db, member.user_id)
                avatar = f"/static/img/64_{(member.user_id % 16) + 1}.png"
                name = user.username or f"User {member.user_id}"  # Safe: username or fallback
                
                html.append(f"""
                    <div class="rep-member">
                        <img src="{avatar}" alt="" class="proposal-comment-avatar">
                        <span class="name">{html_escape(name)}</span>
                    </div>
                """)
            return "\n".join(html)        


        html = [
            "<div class='proposal-card rep-vote-card'>",
            "<div class='instructions'>People chosen to speak for this Circle: 1st choice 🥇, 2nd 🥈, 3rd 🥉</div>",
        ]

        for rank, user_id in reps.items():
            user = await get_user(db, user_id)
            avatar = f"/static/img/64_{(user_id % 16) + 1}.png"
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, "")
            html.append(f"""
                <div class="rep-member">
                    <img src="{avatar}" alt="" class="proposal-comment-avatar">
                    <span class="name">{html_escape(user.username or '')}</span>
                    <span class="medal">{medal}</span>
                </div>
            """)

        html.append("</div>")
        return "\n".join(html)        

    else:
        # if round open return vote card
        
        members = await get_group_members_repo(db, group_id)
        votes = await get_user_rep_points_repo(db, group_id, user_id)
        vote_map = {v.candidate_user_id: v.points for v in votes}

        html = [
            "<div class='proposal-card rep-vote-card'>",
            "<div class='instructions'>Pick 3 people who speak for you: tap your 1st choice 🥇, then your 2nd 🥈, then your 3rd 🥉</div>",
        ]

        for m in members:
            user = await get_user(db, m.user_id)
   #         print("rep ", user.id, user_id)
            if user.id == user_id:
                continue
            points = vote_map.get(m.user_id, 0)
            medal, dimmed = "", "dimmed"

            if points == 3:
                medal, dimmed = "🥇", ""
            elif points == 2:
                medal, dimmed = "🥈", ""
            elif points == 1:
                medal, dimmed = "🥉", ""

            # avatar image based on user_id mod 16
            avatar = f"/static/img/64_{(m.user_id % 16) + 1}.png"

            html.append(f"""
                <div class="rep-member" data-user-id="{m.user_id}">
                    <img src="{avatar}" alt="" class="proposal-comment-avatar">
                    <span class="name">{html_escape(user.username or '')}</span>
                    <span class="medal {dimmed}">{medal}</span>
                </div>
            """)

        html.append("</div>")
        return "\n".join(html)



async def exit_active_fractal(db: AsyncSession, telegram_id: str) -> bool:
    """Clear the user's active fractal (they stay a member; it just stops
    being the one the app opens). Returns False if the user doesn't exist."""
    user = await get_user_by_telegram_id_repo(db, str(telegram_id))
    if not user:
        return False
    await set_active_fractal_repo(db, user.id, None)
    return True
