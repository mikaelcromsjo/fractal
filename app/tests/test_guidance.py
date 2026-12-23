"""The guided banner: guide() for every state (pure, table-driven) and load_state()/endpoints on a real database."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from infrastructure.models import (
    Comment, CommentVote, Fractal, Group, GroupMember, Proposal, ProposalVote, RepresentativeVote, Round, User,
)
from meeting_helpers import DAY, HOUR, MINUTE, START, make_meeting, sign_up_many
from services import fractal_service, guidance, meeting_service as meetings
from services.guidance import GuideState, guide

NOW = datetime(2027, 3, 10, 18, 30, tzinfo=timezone.utc)
ENDS = NOW + timedelta(hours=1, minutes=5)


def S(**kw):
    base = dict(fractal_status="open", is_member=True, in_circle=True, round_status="open", level=0,
                round_ends_at=ENDS, has_proposal=True, rated=0, rate_total=0, rep_picks=0, rep_needed=3, is_meeting=True)
    base.update(kw)
    return GuideState(**base)


# (name, state, step, button action or None, progress label or None, shows time left)
CASES = [
    ("not a member",               GuideState(), "none", None, None, False),
    ("unknown fractal status",     S(fractal_status=None), "none", None, None, False),
    ("cancelled meeting",          S(fractal_status="cancelled", in_circle=False, round_status=None), "none", None, None, False),
    ("signed up, not started",     S(fractal_status="waiting", in_circle=False, round_status=None), "waiting", None, None, False),
    ("check-in open",              S(fractal_status="checkin", in_circle=False, round_status=None), "waiting", None, None, False),
    ("postponed",                  S(fractal_status="postponed", in_circle=False, round_status=None), "waiting", None, None, False),
    ("opening video running",      S(fractal_status="opening", in_circle=False, round_status=None), "opening", None, None, False),
    ("started, circle not made",   S(in_circle=False, round_status=None), "none", None, None, False),
    ("round 1, no idea yet",       S(has_proposal=False), "write_idea", "write", None, True),
    # changed with the demo work: in the second half, picking the 3 people comes BEFORE rating (it was "rate" first)
    ("round 1 half 2, no idea",    S(has_proposal=False, round_status="vote", rate_total=7, rated=0), "pick_reps", "reps", "0 of 3 picked", True),
    ("half 2, picked, rating left", S(round_status="vote", rate_total=7, rated=2, rep_picks=3), "rate", "rate", "2 of 7", True),
    ("idea in, nothing to rate",   S(rate_total=0), "wait_more", "reload", None, True),
    ("rating 4 of 7",              S(rated=4, rate_total=7), "rate", "rate", "4 of 7", True),
    ("rating 0 of 7",              S(rated=0, rate_total=7), "rate", "rate", "0 of 7", True),
    ("all rated, first half",      S(rated=7, rate_total=7), "wait_more", "reload", "7 of 7", True),
    ("all rated, vote half",       S(round_status="vote", rated=7, rate_total=7), "pick_reps", "reps", "0 of 3 picked", True),
    ("two of three picks",         S(round_status="vote", rated=7, rate_total=7, rep_picks=2), "pick_reps", "reps", "2 of 3 picked", True),
    ("small Circle: one to pick",  S(round_status="vote", rated=2, rate_total=2, rep_needed=1), "pick_reps", "reps", "0 of 1 picked", True),
    ("all done",                   S(round_status="vote", rated=7, rate_total=7, rep_picks=3), "done", None, None, True),
    ("alone in the Circle",        S(round_status="vote", rate_total=0, rep_needed=0), "done", None, None, True),
    ("round over for the Circle",  S(round_status="closed", rated=7, rate_total=7, rep_picks=3), "between", "result", None, False),
    ("promoted, fresh",            S(level=1, has_proposal=False, rated=0, rate_total=6), "promoted", "rate", "0 of 6", True),
    ("promoted, fresh (carried idea)", S(level=1, has_proposal=True, rated=0, rate_total=6), "promoted", "rate", "0 of 6", True),
    ("promoted, rating",           S(level=1, rated=2, rate_total=6), "rate", "rate", "2 of 6", True),
    ("promoted, no idea needed",   S(level=2, has_proposal=False, rated=3, rate_total=3, round_status="vote", rep_picks=3), "done", None, None, True),
    ("last Circle, fresh",         S(level=1, last_circle=True, has_proposal=False, rated=0, rate_total=6), "final", "rate", "0 of 6", True),
    ("last Circle, all rated",     S(level=1, last_circle=True, rated=6, rate_total=6), "final", "reload", "6 of 6", True),
    ("last Circle, half time",     S(level=1, last_circle=True, round_status="vote", rated=6, rate_total=6), "final", "reps", "0 of 3 picked", True),
    ("last Circle, nothing to rate", S(level=1, last_circle=True, rate_total=0), "final", "reload", None, True),
    ("meeting over",               S(fractal_status="closed", round_status="closed"), "over", "result", None, False),
    ("meeting over, never in a Circle", S(fractal_status="closed", in_circle=False, round_status=None), "over", "result", None, False),
]


@pytest.mark.parametrize("name,state,step,action,progress,timed", CASES, ids=[c[0] for c in CASES])
def test_guide_for_every_state(name, state, step, action, progress, timed):
    answer = guide(state, NOW)
    assert answer["step"] == step
    assert (answer["button"] or {}).get("action") == action
    assert (answer["progress"] or {}).get("label") == progress
    if step == "none":
        assert answer["text"] == ""                              # the banner stays hidden
    else:
        assert answer["text"].strip()
    assert (answer["seconds_left"] is not None) == timed
    if timed:
        assert answer["seconds_left"] == int((ENDS - NOW).total_seconds())
        assert answer["round_ends_at"] == ENDS.isoformat()
    else:
        assert answer["round_ends_at"] is None


def test_every_step_is_reachable_and_named():
    assert {c[2] for c in CASES} == set(guidance.STEPS)


def test_one_sentence_per_step_and_plain_words():
    for name, state, step, *_ in CASES:
        text = guide(state, NOW)["text"]
        for jargon in ("Gold", "Silver", "Bronze", "HAVE to", "EVERY", "medal"):
            assert jargon not in text, (name, text)


def test_last_circle_says_information_only_and_never_offers_writing():
    for state in (S(level=1, last_circle=True, rated=0, rate_total=6), S(level=1, last_circle=True, rated=6, rate_total=6),
                  S(level=1, last_circle=True, round_status="vote", rate_total=6)):
        answer = guide(state, NOW)
        assert answer["step"] == "final"
        assert "last Circle" in answer["text"] and "nobody writes new ideas" in answer["text"]
        assert "Voting and comments go on until the most trusted people and the best ideas are collected" in answer["text"]
        assert (answer["button"] or {}).get("action") != "write"


def test_a_later_round_with_several_circles_is_not_the_last_circle():
    assert guide(S(level=1, last_circle=False, has_proposal=False, rated=0, rate_total=6), NOW)["step"] == "promoted"
    assert guide(S(level=0, last_circle=True), NOW)["step"] != "final"       # a first round is never "the last Circle"


def test_rating_text_says_what_happens_if_you_skip():
    text = guide(S(rated=4, rate_total=7), NOW)["text"]
    assert "skip" in text and "no rating from you" in text and "still ends on time" in text
    assert "have to" not in text.lower()


def test_pick_text_uses_1st_2nd_3rd_choice():
    text = guide(S(round_status="vote", rated=1, rate_total=1), NOW)["text"]
    assert "1st choice" in text and "2nd" in text and "3rd" in text
    assert "chooses without your voice" in text


def test_write_idea_covers_introducing_yourself_in_one_sentence():
    text = guide(S(has_proposal=False), NOW)["text"]
    assert "hello" in text.lower() and "One sentence is enough" in text


def test_progress_never_exceeds_total():
    assert guide(S(rated=9, rate_total=7, round_status="vote", rep_picks=3), NOW)["step"] == "done"
    assert guidance._progress(9, 7)["label"] == "7 of 7"


def test_seconds_left_stops_at_zero():
    late = guide(S(rated=1, rate_total=3), ENDS + timedelta(minutes=3))
    assert late["seconds_left"] == 0


def test_can_ask_help_only_for_running_meetings_in_a_circle():
    assert guide(S(has_proposal=False), NOW)["can_ask_help"] is True
    assert guide(S(has_proposal=False, is_meeting=False), NOW)["can_ask_help"] is False   # old fractal: no host
    assert guide(S(round_status="closed"), NOW)["can_ask_help"] is False
    assert guide(S(fractal_status="waiting", in_circle=False, round_status=None), NOW)["can_ask_help"] is False
    assert guide(S(fractal_status="closed"), NOW)["can_ask_help"] is False


# ---------------------------------------------------------------- reading the facts from the database



async def started_meeting(db, people=6, group_size=3):
    """A meeting that has started with everyone checked in. Returns (fractal, members, groups)."""
    f = await make_meeting(db, group_size=group_size, min_participants=2, host_email="host@example.com")
    members = await sign_up_many(db, f, people, START - 10 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    await db.refresh(f)
    assert f.status == "open"
    rnd = (await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().first()
    groups = (await db.execute(select(Group).where(Group.round_id == rnd.id).order_by(Group.id))).scalars().all()
    return f, members, groups


async def circle_users(db, group):
    rows = (await db.execute(select(GroupMember.user_id).where(GroupMember.group_id == group.id).order_by(GroupMember.id))).all()
    return [r[0] for r in rows]


async def add_proposal(db, f, group, rnd_id, user_id, title="Idea"):
    p = Proposal(fractal_id=f.id, group_id=group.id, round_id=rnd_id, title=title, body="", creator_user_id=user_id)
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return p


@pytest.mark.asyncio
async def test_load_state_follows_a_person_through_round_one(db):
    f, members, groups = await started_meeting(db)
    group = groups[0]
    a, b, c = await circle_users(db, group)
    rnd_id = group.round_id

    state = await guidance.load_state(db, a, f.id)
    assert (state.fractal_status, state.in_circle, state.round_status, state.level) == ("open", True, "open", 0)
    assert state.is_meeting and not state.has_proposal and state.rate_total == 0
    assert state.round_ends_at == meetings._aware((await db.get(Round, rnd_id)).started_at) + timedelta(minutes=f.meta["round_time"])
    assert guide(state, NOW)["step"] == "write_idea"

    mine = await add_proposal(db, f, group, rnd_id, a, "Mine")
    theirs_b = await add_proposal(db, f, group, rnd_id, b, "From B")
    theirs_c = await add_proposal(db, f, group, rnd_id, c, "From C")
    db.add(Comment(proposal_id=theirs_b.id, user_id=c, text="nice", group_id=group.id))
    db.add(Comment(proposal_id=mine.id, user_id=a, text="my own comment", group_id=group.id))   # own comments are not rated
    await db.commit()

    state = await guidance.load_state(db, a, f.id)
    assert state.has_proposal and (state.rated, state.rate_total) == (0, 3)      # 2 ideas + 1 comment by others
    assert guide(state, NOW)["progress"]["label"] == "0 of 3"

    db.add(ProposalVote(proposal_id=theirs_b.id, voter_user_id=a, round_id=rnd_id, score=7))
    await db.commit()
    state = await guidance.load_state(db, a, f.id)
    assert (state.rated, state.rate_total) == (1, 3)
    comment = (await db.execute(select(Comment).where(Comment.user_id == c))).scalars().one()
    db.add(ProposalVote(proposal_id=theirs_c.id, voter_user_id=a, round_id=rnd_id, score=5))
    db.add(CommentVote(comment_id=comment.id, voter_user_id=a, vote=2))
    await db.commit()
    state = await guidance.load_state(db, a, f.id)
    assert (state.rated, state.rate_total) == (3, 3)
    assert guide(state, NOW)["step"] == "wait_more"          # first half: more ideas may still come

    await fractal_service.round_half_way_service(db, f.id)    # second half: the round goes to "vote"
    state = await guidance.load_state(db, a, f.id)
    assert state.round_status == "vote" and state.rep_needed == 2    # a Circle of three: two others to pick
    assert guide(state, NOW)["step"] == "pick_reps"
    db.add(RepresentativeVote(group_id=group.id, round_id=rnd_id, voter_user_id=a, candidate_user_id=b, points=3))
    await db.commit()
    state = await guidance.load_state(db, a, f.id)
    assert state.rep_picks == 1
    assert guide(state, NOW)["progress"]["label"] == "1 of 2 picked"
    db.add(RepresentativeVote(group_id=group.id, round_id=rnd_id, voter_user_id=a, candidate_user_id=c, points=2))
    await db.commit()
    assert guide(await guidance.load_state(db, a, f.id), NOW)["step"] == "done"


@pytest.mark.asyncio
async def test_load_state_for_people_who_are_not_in_a_circle(db):
    f, members, groups = await started_meeting(db, people=6)
    outsider = await meetings.signup_email(db, await _other(db), "z@example.com", "Zed", now=START - DAY)
    assert (await guidance.load_state(db, outsider.user.id, f.id)).is_member is False        # not in this meeting
    assert guide(await guidance.load_state(db, outsider.user.id, f.id), NOW)["step"] == "none"
    assert guide(await guidance.load_state(db, 987654, f.id), NOW)["step"] == "none"          # unknown user
    assert guide(await guidance.load_state(db, members[0].user_id, 987654), NOW)["step"] == "none"   # unknown fractal


async def _other(db):
    return await make_meeting(db, name="Other", start=START + 5 * DAY, now=START - 3 * DAY)


@pytest.mark.asyncio
async def test_a_person_who_did_not_check_in_gets_no_banner(db):
    f = await make_meeting(db, min_participants=2)
    members = await sign_up_many(db, f, 4, START - 10 * DAY)
    for m in members[:3]:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    await db.refresh(f)
    assert f.status == "open"
    assert guide(await guidance.load_state(db, members[3].user_id, f.id), NOW)["step"] == "none"       # no_show
    assert guide(await guidance.load_state(db, members[0].user_id, f.id), NOW)["step"] == "write_idea"


@pytest.mark.asyncio
async def test_promotion_and_the_end_of_the_meeting(db):
    f, members, groups = await started_meeting(db, people=6, group_size=3)       # two Circles of 3
    assert len(groups) == 2
    first_round = groups[0].round_id
    gold_by_group = {}
    for g in groups:
        users = await circle_users(db, g)
        for voter in users:                      # everyone picks the first person as their 1st choice
            others = [u for u in users if u != voter]
            db.add(RepresentativeVote(group_id=g.id, round_id=first_round, voter_user_id=voter,
                                      candidate_user_id=users[0] if voter != users[0] else users[1], points=3))
        gold_by_group[g.id] = users[0]
    await db.commit()
    await fractal_service.round_half_way_service(db, f.id)
    await fractal_service.close_last_round(db, f.id)         # scores, promotes the golds to a new round
    await db.refresh(f)
    assert f.status == "open"

    chosen = list(gold_by_group.values())
    state = await guidance.load_state(db, chosen[0], f.id)
    assert state.level == 1 and state.round_status == "open"
    # (changed with the demo work) two Circles made ONE Circle at level 1: that is the LAST Circle, information only
    assert state.last_circle is True
    assert guide(state, NOW)["step"] == "final"

    top = (await db.execute(select(Group).where(Group.fractal_id == f.id, Group.level == 1))).scalars().one()
    promoted_ids = set(await circle_users(db, top))
    left_behind = next(m.user_id for m in members if m.user_id not in promoted_ids)
    assert chosen[0] in promoted_ids
    state = await guidance.load_state(db, left_behind, f.id)
    assert state.level == 0 and state.round_status == "closed"
    assert guide(state, NOW)["step"] == "between"

    await fractal_service.round_half_way_service(db, f.id)
    await fractal_service.close_last_round(db, f.id)         # final Circle closes: meeting over
    await db.refresh(f)
    assert f.status == "closed"
    for user_id in (chosen[0], left_behind):
        assert guide(await guidance.load_state(db, user_id, f.id), NOW)["step"] == "over"


@pytest.mark.asyncio
async def test_active_fractal_is_used_when_no_fractal_id_is_given(db):
    f, members, groups = await started_meeting(db)
    user = await db.get(User, members[0].user_id)
    assert guide(await guidance.load_state(db, user.id), NOW)["step"] == "none"      # no active fractal set
    user.active_fractal_id = f.id
    await db.commit()
    assert guide(await guidance.load_state(db, user.id), NOW)["step"] == "write_idea"


# ---------------------------------------------------------------- the HTTP endpoint

@pytest.mark.asyncio
async def test_guidance_endpoint(client, db):
    f, members, groups = await started_meeting(db)
    user_id = (await circle_users(db, groups[0]))[0]
    r = await client.get("/api/v1/guidance", params={"user_id": user_id, "fractal_id": f.id})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] and body["step"] == "write_idea" and body["button"]["action"] == "write"
    assert body["can_ask_help"] is True and body["server_time"] and body["round_ends_at"]
    # nothing secret in the answer
    flat = r.text.lower()
    for secret in ("token", "@example.com", "/me/", "email"):
        assert secret not in flat
    # a stranger id and a missing id are handled
    assert (await client.get("/api/v1/guidance", params={"user_id": 99999, "fractal_id": f.id})).json()["step"] == "none"
    assert (await client.get("/api/v1/guidance")).status_code == 422
