"""Check-in window edges and late arrivals (fake clock)."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from infrastructure.models import GroupMember
from meeting_helpers import DAY, HOUR, MINUTE, START, make_meeting, outbox, sign_up, sign_up_many
from services import meeting_service as meetings

pytestmark = pytest.mark.asyncio
SECOND = timedelta(seconds=1)


async def test_checkin_window_edges(db):
    f = await make_meeting(db)
    m = await sign_up(db, f, "ann@example.com", START - 5 * DAY)
    opens = START - 60 * MINUTE
    with pytest.raises(meetings.CheckinNotOpen) as early:
        await meetings.check_in(db, f, m, "confirm", now=opens - SECOND)
    assert early.value.code == "checkin_not_open"
    assert early.value.extra["opens_at"] == opens.isoformat()
    await meetings.check_in(db, f, m, "confirm", now=opens)                       # exactly T-60: open
    assert m.status == "confirmed" and m.confirmed_at == opens
    await meetings.check_in(db, f, m, "decline", now=START + 5 * MINUTE - SECOND)  # still open
    assert m.status == "declined"
    await meetings.check_in(db, f, m, "confirm", now=START + 5 * MINUTE)           # last second
    assert m.status == "confirmed"
    with pytest.raises(meetings.CheckinClosed) as late:
        await meetings.check_in(db, f, m, "confirm", now=START + 5 * MINUTE + SECOND)
    assert late.value.code == "checkin_closed"


async def test_checkin_window_follows_checkin_minutes(db):
    f = await make_meeting(db, checkin_minutes=30)
    m = await sign_up(db, f, "ann@example.com", START - 5 * DAY)
    with pytest.raises(meetings.CheckinNotOpen):
        await meetings.check_in(db, f, m, "confirm", now=START - 31 * MINUTE)
    await meetings.check_in(db, f, m, "confirm", now=START - 30 * MINUTE)


async def test_bad_action_and_closed_meetings_are_refused(db):
    f = await make_meeting(db)
    m = await sign_up(db, f, "ann@example.com", START - 5 * DAY)
    with pytest.raises(meetings.Invalid):
        await meetings.check_in(db, f, m, "maybe", now=START - 10 * MINUTE)
    await meetings.cancel(db, f)
    with pytest.raises(meetings.Conflict):
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)


async def test_confirm_is_repeatable_and_decline_can_be_undone(db):
    f = await make_meeting(db)
    m = await sign_up(db, f, "ann@example.com", START - 5 * DAY)
    await meetings.check_in(db, f, m, "decline", now=START - 30 * MINUTE)
    assert m.status == "declined" and m.confirmed_at is None
    await meetings.check_in(db, f, m, "confirm", now=START - 20 * MINUTE)
    first = m.confirmed_at
    await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    assert m.status == "confirmed" and m.confirmed_at == first


async def test_late_check_in_after_start_joins_the_smallest_circle(db):
    f = await make_meeting(db, group_size=4, min_participants=2)
    members = await sign_up_many(db, f, 7, START - 5 * DAY)
    for m in members[:6]:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START)
    await db.refresh(f)
    assert f.status == "open"
    mails_before = len(await outbox(db))
    latecomer = members[6]
    assert latecomer.status == "no_show"
    await meetings.check_in(db, f, latecomer, "confirm", now=START + 4 * MINUTE)
    assert latecomer.status == "confirmed"
    rows = (await db.execute(select(GroupMember).where(GroupMember.user_id == latecomer.user_id))).scalars().all()
    assert len(rows) == 1
    started = [m for m in (await outbox(db))[mails_before:] if m.subject.startswith("Started")]
    assert len(started) == 1 and "Circle" in started[0].body_text
    await meetings.check_in(db, f, latecomer, "confirm", now=START + 5 * MINUTE)   # again: not placed twice
    assert len((await db.execute(select(GroupMember).where(GroupMember.user_id == latecomer.user_id))).scalars().all()) == 1
    with pytest.raises(meetings.Conflict):                                          # in a Circle now: too late to decline
        await meetings.check_in(db, f, latecomer, "decline", now=START + 5 * MINUTE)


async def test_nobody_can_join_after_the_grace_period(db):
    f = await make_meeting(db, min_participants=1)
    a, b = await sign_up_many(db, f, 2, START - 5 * DAY)
    await meetings.check_in(db, f, a, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START)
    with pytest.raises(meetings.CheckinClosed):
        await meetings.check_in(db, f, b, "confirm", now=START + 6 * MINUTE)
    assert (await db.execute(select(GroupMember).where(GroupMember.user_id == b.user_id))).scalars().all() == []


async def test_postponed_meeting_has_no_checkin(db):
    f = await make_meeting(db, min_participants=5)
    a, b = await sign_up_many(db, f, 2, START - 5 * DAY)
    await meetings.check_in(db, f, a, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START)
    await db.refresh(f)
    assert f.status == "postponed"
    with pytest.raises(meetings.Conflict) as err:
        await meetings.check_in(db, f, b, "confirm", now=START + MINUTE)
    assert err.value.code == "wrong_state"


async def test_member_view_tells_the_person_what_they_can_do(db):
    f = await make_meeting(db)
    m = await sign_up(db, f, "ann@example.com", START - 5 * DAY, name="Ann Lee")
    early = await meetings.member_view(db, f, m, now=START - 2 * HOUR)
    assert early["checkin"] == {"open": False, "can_confirm": False, "can_decline": False}
    assert early["person"]["name"] == "Ann Lee" and early["person"]["status"] == "signed_up"
    assert early["circle"] is None and early["dashboard"] is None
    window = await meetings.member_view(db, f, m, now=START - 30 * MINUTE)
    assert window["checkin"] == {"open": True, "can_confirm": True, "can_decline": True}
    await meetings.check_in(db, f, m, "confirm", now=START - 30 * MINUTE)
    done = await meetings.member_view(db, f, m, now=START - 29 * MINUTE)
    assert done["person"]["status"] == "confirmed"
    assert done["checkin"] == {"open": True, "can_confirm": False, "can_decline": True}
