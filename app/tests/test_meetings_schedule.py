"""The poller's pre-start work with a fake clock: reminders, check-in, start / postpone."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from infrastructure.models import Contact, Fractal, FractalMember, Group, GroupMember, NotificationLog, Round
from meeting_helpers import DAY, HOUR, MINUTE, START, make_meeting, outbox, sent_kinds, sign_up, sign_up_many, statuses
from services import fractal_service, meeting_service as meetings

pytestmark = pytest.mark.asyncio


async def tick(db, now):
    await meetings.run_schedule(db, now)


async def reminders_for_signup_at(db, signup_before_start):
    """Sign one verified person up `signup_before_start` before the start, run the poller
    every 10 minutes until the start, return the logged kinds for that person."""
    f = await make_meeting(db, now=START - 20 * DAY)
    signup_time = START - signup_before_start
    member = await sign_up(db, f, "ann@example.com", signup_time)
    now = signup_time
    while now < START - MINUTE:
        # the poller runs every minute in real life; every 3 hours (every 10 minutes near the end) is enough here
        now += 3 * HOUR if START - now > 3 * HOUR else 10 * MINUTE
        await tick(db, min(now, START - MINUTE))
    return f, await sent_kinds(db, f, member.user_id)


@pytest.mark.parametrize("before,expected", [
    (14 * DAY, ["checkin_open", "reminder_1d", "reminder_2w", "reminder_3d"]),   # exactly 2 weeks before
    (3 * DAY, ["checkin_open", "reminder_1d", "reminder_3d"]),
    (1 * DAY, ["checkin_open", "reminder_1d"]),
    (40 * MINUTE, ["checkin_open"]),
    (2 * DAY, ["checkin_open", "reminder_1d"]),                                  # the plan's example
    (17 * DAY, ["checkin_open", "reminder_1d", "reminder_2w", "reminder_3d"]),
])
async def test_signup_timing_decides_which_reminders_are_sent(db, before, expected):
    _, kinds = await reminders_for_signup_at(db, before)
    assert kinds == sorted(expected)


async def test_signup_confirmation_is_sent_at_signup_and_reminders_come_on_time(db):
    f = await make_meeting(db)
    member = await sign_up(db, f, "ann@example.com", START - 15 * DAY)
    assert [m.subject for m in await outbox(db)] == ["You are signed up: Test meeting"]
    await tick(db, START - 14 * DAY - MINUTE)          # one minute too early
    assert await sent_kinds(db, f) == []
    await tick(db, START - 14 * DAY)
    assert await sent_kinds(db, f) == ["reminder_2w"]
    assert (await outbox(db))[-1].subject == "In two weeks: Test meeting"
    await tick(db, START - 3 * DAY)
    await tick(db, START - 1 * DAY)
    assert await sent_kinds(db, f, member.user_id) == ["reminder_1d", "reminder_2w", "reminder_3d"]


async def test_running_the_poller_twice_sends_nothing_twice(db):
    f = await make_meeting(db)
    await sign_up_many(db, f, 5, START - 15 * DAY)
    before = len(await outbox(db))
    for when in (START - 14 * DAY, START - 3 * DAY, START - HOUR, START - 30 * MINUTE):
        await tick(db, when)
        count = len(await outbox(db))
        await tick(db, when)      # same moment again: a restart, or --reload
        await tick(db, when + MINUTE)
        assert len(await outbox(db)) == count
    assert len(await outbox(db)) - before == 5 * 3   # per person: 2w, 3d and the check-in message (one mail each)


async def test_after_downtime_only_the_latest_reminder_is_sent(db):
    f = await make_meeting(db)
    member = await sign_up(db, f, "ann@example.com", START - 15 * DAY)
    await tick(db, START - 20 * HOUR)       # the poller was down for two weeks: 2w, 3d, 1d all due
    assert await sent_kinds(db, f, member.user_id) == ["reminder_1d"]
    await tick(db, START - 19 * HOUR)
    assert await sent_kinds(db, f, member.user_id) == ["reminder_1d"]


async def test_reminders_only_go_to_verified_emails(db):
    f = await make_meeting(db)
    unverified = await sign_up(db, f, "u@example.com", START - 15 * DAY, verify=False)
    verified = await sign_up(db, f, "v@example.com", START - 15 * DAY)
    await tick(db, START - 14 * DAY)
    mails = await outbox(db)
    reminders = [m for m in mails if m.subject.startswith("In two weeks")]
    assert len(reminders) == 1
    # clicking the verify link later makes the next due reminder flow
    contact = (await db.execute(select(Contact).where(Contact.user_id == unverified.user_id))).scalars().first()
    contact.verified_at = START - 13 * DAY
    await db.commit()
    await tick(db, START - 3 * DAY)
    assert "reminder_3d" in await sent_kinds(db, f, unverified.user_id)
    assert "reminder_2w" not in await sent_kinds(db, f, unverified.user_id)  # latest due only


async def test_unverified_signup_still_gets_the_confirmation_mail(db):
    f = await make_meeting(db)
    await sign_up(db, f, "u@example.com", START - 15 * DAY, verify=False)
    mails = await outbox(db)
    assert len(mails) == 1 and mails[0].to_address == "u@example.com"
    assert "/verify/" in mails[0].body_text and "/api/v1/meetings/verify/" not in mails[0].body_text


async def test_status_moves_to_checkin_at_the_checkin_time(db):
    f = await make_meeting(db)
    await sign_up_many(db, f, 3, START - 15 * DAY)
    await tick(db, START - 61 * MINUTE)
    await db.refresh(f)
    assert f.status == "waiting"
    await tick(db, START - 60 * MINUTE)
    await db.refresh(f)
    assert f.status == "checkin"
    assert (await sent_kinds(db, f)).count("checkin_open") == 3


async def test_checkin_message_goes_to_signed_up_not_declined_and_to_late_signups(db):
    f = await make_meeting(db)
    a, b = await sign_up_many(db, f, 2, START - 15 * DAY)
    await tick(db, START - 70 * MINUTE)
    await tick(db, START - 59 * MINUTE)
    b.status = "declined"
    await db.commit()
    late = await sign_up(db, f, "late@example.com", START - 30 * MINUTE)
    await tick(db, START - 29 * MINUTE)
    kinds = [(row.user_id) for row in (await db.execute(select(NotificationLog).where(
        NotificationLog.kind == "checkin_open"))).scalars()]
    assert late.user_id in kinds and a.user_id in kinds
    await tick(db, START - 28 * MINUTE)
    assert len(await sent_kinds(db, f, late.user_id)) == 1


async def test_start_sorts_only_confirmed_and_marks_the_rest_no_show(db):
    f = await make_meeting(db, group_size=5)
    members = await sign_up_many(db, f, 12, START - 15 * DAY)
    await tick(db, START - 59 * MINUTE)
    for m in members[:10]:
        await meetings.check_in(db, f, m, "confirm", now=START - 30 * MINUTE)
    await meetings.check_in(db, f, members[10], "decline", now=START - 20 * MINUTE)
    await tick(db, START)
    await db.refresh(f)
    assert f.status == "open"
    in_groups = set((await db.execute(select(GroupMember.user_id))).scalars().all())
    assert in_groups == {m.user_id for m in members[:10]}
    await db.refresh(members[10]); await db.refresh(members[11])
    assert members[10].status == "declined" and members[11].status == "no_show"
    assert len((await db.execute(select(Round))).scalars().all()) == 1
    assert sum(1 for s in await statuses(db, f) if s == "confirmed") == 10


async def test_start_sends_started_with_the_circle_to_confirmed_only(db):
    f = await make_meeting(db, group_size=5)
    members = await sign_up_many(db, f, 6, START - 2 * DAY)
    for m in members[:5]:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await tick(db, START)
    mails = [m for m in await outbox(db) if m.subject.startswith("Started")]
    assert len(mails) == 5
    assert all("You are in Circle 1 of 1, with" in m.body_text for m in mails)
    assert all("Person5" not in m.body_text for m in mails)
    # a second poll (restart) changes nothing
    await tick(db, START + MINUTE)
    assert len([m for m in await outbox(db) if m.subject.startswith("Started")]) == 5
    assert len((await db.execute(select(Round))).scalars().all()) == 1


async def test_too_few_confirmed_postpones_and_tells_confirmed_people_and_host(db):
    f = await make_meeting(db, min_participants=4, host_email="host@example.com")
    members = await sign_up_many(db, f, 6, START - 2 * DAY)
    for m in members[:3]:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await tick(db, START)
    await db.refresh(f)
    assert f.status == "postponed"
    assert (await db.execute(select(Round))).scalars().all() == []
    mails = await outbox(db)
    postponed = [m for m in mails if m.subject.startswith("Postponed")]
    host_mail = [m for m in mails if m.subject.startswith("Action needed")]
    assert sorted(m.to_address for m in postponed) == ["p0@example.com", "p1@example.com", "p2@example.com"]
    assert [m.to_address for m in host_mail] == ["host@example.com"]
    assert "/host/" in host_mail[0].body_text
    # the poller ignores a postponed meeting
    count = len(mails)
    await tick(db, START + HOUR)
    await tick(db, START + DAY)
    await db.refresh(f)
    assert f.status == "postponed" and len(await outbox(db)) == count


async def test_postponed_meeting_returns_to_the_schedule_when_the_host_sets_a_new_time(db):
    f = await make_meeting(db, min_participants=4)
    members = await sign_up_many(db, f, 6, START - 2 * DAY)
    for m in members[:3]:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await tick(db, START)
    new_start = START + 3 * DAY
    await meetings.postpone(db, f, new_start, now=START + HOUR)
    await db.refresh(f)
    assert f.status == "waiting" and f.start_date == new_start
    assert set(await statuses(db, f)) == {"signed_up"}          # everybody checks in again
    rescheduled = [m for m in await outbox(db) if m.subject.startswith("New time")]
    assert len(rescheduled) == 6
    # earlier schedule messages were forgotten: the new schedule is sent again
    await tick(db, new_start - 1 * DAY)
    assert "reminder_1d" in await sent_kinds(db, f)
    await tick(db, new_start - 59 * MINUTE)
    await db.refresh(f)
    assert f.status == "checkin"
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=new_start - 30 * MINUTE)
    await tick(db, new_start)
    await db.refresh(f)
    assert f.status == "open"
    assert len((await db.execute(select(GroupMember))).scalars().all()) == 6


async def test_postponing_twice_sends_the_postponed_notice_twice(db):
    f = await make_meeting(db, min_participants=4, host_email="host@example.com")
    members = await sign_up_many(db, f, 2, START - 2 * DAY)
    await meetings.check_in(db, f, members[0], "confirm", now=START - 10 * MINUTE)
    await tick(db, START)
    await meetings.postpone(db, f, START + DAY, now=START + HOUR)
    await meetings.check_in(db, f, members[0], "confirm", now=START + DAY - 10 * MINUTE)
    await tick(db, START + DAY)
    assert len([m for m in await outbox(db) if m.subject.startswith("Postponed")]) == 2


async def test_host_can_start_anyway_and_cancel(db):
    f = await make_meeting(db, min_participants=10)
    members = await sign_up_many(db, f, 3, START - 2 * DAY)
    with pytest.raises(meetings.Conflict):          # nobody checked in yet
        await meetings.host_start(db, f, now=START - 50 * MINUTE)
    await meetings.check_in(db, f, members[0], "confirm", now=START - 30 * MINUTE)
    await meetings.check_in(db, f, members[1], "confirm", now=START - 30 * MINUTE)
    await meetings.host_start(db, f, now=START - 20 * MINUTE)
    await db.refresh(f)
    assert f.status == "open" and f.start_date == START - 20 * MINUTE
    assert len((await db.execute(select(GroupMember))).scalars().all()) == 2
    with pytest.raises(meetings.Conflict):
        await meetings.cancel(db, f)


async def test_cancel_notifies_everyone_and_stops_the_schedule(db):
    f = await make_meeting(db)
    await sign_up_many(db, f, 3, START - 5 * DAY)
    before = len(await outbox(db))
    await meetings.cancel(db, f, now=START - 4 * DAY)
    assert len([m for m in await outbox(db) if m.subject.startswith("Cancelled")]) == 3
    await tick(db, START - 3 * DAY)
    await tick(db, START)
    await db.refresh(f)
    assert f.status == "cancelled" and len(await outbox(db)) == before + 3


async def test_broadcast_reaches_signed_up_and_confirmed_people(db):
    f = await make_meeting(db)
    a, b, c = await sign_up_many(db, f, 3, START - 5 * DAY)
    c.status = "declined"
    await db.commit()
    assert await meetings.broadcast(db, f, "Bring a pen <b>please</b>") == 2
    sent = [m for m in await outbox(db) if m.subject.startswith("Message from the host")]
    assert len(sent) == 2 and all("Bring a pen <b>please</b>" in m.body_text for m in sent)
    assert all("<b>please" not in m.body_html for m in sent)
    await meetings.broadcast(db, f, "Bring a pen <b>please</b>")   # the same text again is allowed
    assert len([m for m in await outbox(db) if m.subject.startswith("Message from the host")]) == 4
    with pytest.raises(meetings.Invalid):
        await meetings.broadcast(db, f, "   ")


async def test_old_style_fractals_still_start_on_time_with_everybody(db):
    """A fractal made the old way (no meeting settings): joined members are confirmed
    at once and the poller starts it at start_date, exactly as before."""
    f = await fractal_service.create_fractal(db, "Old style", "d", START, settings={"group_size": 5})
    for i in range(7):
        await fractal_service.join_fractal(db, {"username": f"u{i}", "telegram_id": str(20000 + i)}, f.id)
    assert set(await statuses(db, f)) == {"confirmed"}
    await fractal_service.check_fractals(db, START - MINUTE)
    await db.refresh(f)
    assert f.status == "waiting"
    await fractal_service.check_fractals(db, START)
    await db.refresh(f)
    assert f.status == "open"
    assert len((await db.execute(select(GroupMember))).scalars().all()) == 7
    assert f.slug and len(f.slug) == 8     # new fractals get a slug too


async def test_start_fractal_without_a_member_list_uses_confirmed_members(db):
    f = await fractal_service.create_fractal(db, "Old style", "d", START, settings={"group_size": 5})
    for i in range(4):
        await fractal_service.join_fractal(db, {"username": f"u{i}", "telegram_id": str(20000 + i)}, f.id)
    members = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == f.id))).scalars().all()
    members[3].status = "signed_up"
    await db.commit()
    round0 = await fractal_service.start_fractal(db, f.id)
    assert round0.level == 0
    assert len((await db.execute(select(GroupMember))).scalars().all()) == 3


async def test_halfway_is_state_based_and_survives_downtime(db, monkeypatch):
    f = await fractal_service.create_fractal(db, "Rounds", "d", START, settings={"group_size": 5, "round_time": 60})
    for i in range(4):
        await fractal_service.join_fractal(db, {"username": f"u{i}", "telegram_id": str(20000 + i)}, f.id)
    round0 = await fractal_service.start_fractal(db, f.id, now=START)
    assert round0.started_at == START
    calls = []
    original = fractal_service.round_half_way_service

    async def spy(db_, fractal_id):
        calls.append(fractal_id)
        return await original(db_, fractal_id)

    monkeypatch.setattr(fractal_service, "round_half_way_service", spy)
    await fractal_service.check_fractals(db, START + 29 * MINUTE)
    assert calls == []
    # the server was down from minute 20 to minute 50: halfway (30) is long past
    await fractal_service.check_fractals(db, START + 50 * MINUTE)
    await db.refresh(round0)
    assert calls == [f.id] and round0.status == "vote"
    await fractal_service.check_fractals(db, START + 51 * MINUTE)
    assert calls == [f.id]                 # once only
