"""The "I'm stuck" button: stored, rate-limited per person, mailed to the host, listed on the host page."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from infrastructure.models import Fractal, Group, GroupMember, HelpRequest, User
from meeting_helpers import DAY, MINUTE, START, make_meeting, outbox, sign_up_many
from routers import meeting_pages
from services import meeting_service as meetings, tokens

pytestmark = pytest.mark.asyncio
BASE = "/api/v1/meetings"


async def running(db, people=6, name="Stuck test", **kw):
    f = await make_meeting(db, name=name, group_size=3, min_participants=2, host_email="host@example.com", **kw)
    members = await sign_up_many(db, f, people, START - 10 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    await db.refresh(f)
    assert f.status == "open"
    return f, members


def host_mails(mails):
    return [m for m in mails if m.to_address == "host@example.com" and m.subject.startswith("Someone needs help")]


async def test_stuck_is_stored_with_the_circle_number_and_mailed_to_the_host(db):
    f, members = await running(db)
    when = START + 20 * MINUTE
    req = await meetings.report_stuck(db, f, members[0].user_id, now=when)
    circle = await meetings.circle_number_of(db, f, members[0].user_id)
    assert req.circle_number == circle["circle_number"] and req.round_level == 0
    mails = host_mails(await outbox(db))
    assert len(mails) == 1
    first = (await db.get(User, members[0].user_id)).username.split()[0]
    assert first in mails[0].body_text and f"Circle {circle['circle_number']}" in mails[0].body_text
    assert "/host/" in mails[0].body_text                                   # the link to the host page
    assert "@example.com" not in mails[0].body_text.replace("host@example.com", "")   # nobody's address in the mail


async def test_one_ask_per_person_per_five_minutes(db):
    f, members = await running(db)
    t = START + 20 * MINUTE
    await meetings.report_stuck(db, f, members[0].user_id, now=t)
    for later in (t + MINUTE, t + 4 * MINUTE + timedelta(seconds=59)):
        with pytest.raises(meetings.RateLimited) as caught:
            await meetings.report_stuck(db, f, members[0].user_id, now=later)
        assert 1 <= caught.value.extra["retry_after"] <= 300
    await meetings.report_stuck(db, f, members[1].user_id, now=t + MINUTE)    # somebody else is not limited
    await meetings.report_stuck(db, f, members[0].user_id, now=t + 5 * MINUTE)   # after five minutes: again
    rows = (await db.execute(select(HelpRequest).where(HelpRequest.fractal_id == f.id))).scalars().all()
    assert len(rows) == 3
    assert len(host_mails(await outbox(db))) == 3                             # a refused ask sends nothing


async def test_the_hosts_inbox_is_protected_but_every_ask_is_listed(db):
    f, members = await running(db, people=12)
    t = START + 20 * MINUTE
    for i, m in enumerate(members):
        await meetings.report_stuck(db, f, m.user_id, now=t + i * MINUTE)
    assert len(host_mails(await outbox(db))) == meetings.STUCK_MAILS_PER_HOUR
    hv = await meetings.host_view(db, f, now=t + 15 * MINUTE)
    assert len(hv["stuck"]) == 12 and hv["stuck"][0]["at"] > hv["stuck"][-1]["at"]     # newest first


async def test_not_in_a_circle_or_not_running_or_old_fractal(db):
    f, members = await running(db, people=4)
    stranger = User(username="Stranger", telegram_id="web-stranger")
    db.add(stranger)
    await db.commit()
    with pytest.raises(meetings.Forbidden):
        await meetings.report_stuck(db, f, stranger.id, now=START + 30 * MINUTE)
    waiting = await make_meeting(db, name="Not started", start=START + 9 * DAY, now=START)
    with pytest.raises(meetings.Conflict):
        await meetings.report_stuck(db, waiting, members[0].user_id, now=START + 30 * MINUTE)
    old = Fractal(name="Old", start_date=START, status="open", meta={}, slug=None)
    db.add(old)
    await db.commit()
    with pytest.raises(meetings.Conflict):
        await meetings.report_stuck(db, old, members[0].user_id, now=START + 30 * MINUTE)
    assert (await db.execute(select(HelpRequest))).scalars().all() == []


async def test_a_meeting_without_a_host_address_still_stores_the_ask(db):
    f = await make_meeting(db, group_size=3, min_participants=2)               # no host_email
    members = await sign_up_many(db, f, 4, START - 10 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    await meetings.report_stuck(db, f, members[0].user_id, now=START + 20 * MINUTE)
    assert len((await meetings.host_view(db, f))["stuck"]) == 1


# ---------------------------------------------------------------- pages and HTTP

def host_path(f):
    return f"/m/{f.slug}/host/{tokens.host_token(f.id)}"


async def test_host_page_lists_the_asks_and_escapes_names(client, db):
    f, members = await running(db)
    user = await db.get(User, members[0].user_id)
    user.username = '"><script>alert(1)</script>'
    await db.commit()
    await meetings.report_stuck(db, f, members[0].user_id, now=START + 20 * MINUTE)
    html = (await client.get(host_path(f))).text
    assert "People who asked for help" in html and "Circle " in html
    assert "<script>alert(1)</script>" not in html


async def test_host_page_has_no_help_card_when_nobody_asked(client, db):
    f, members = await running(db)
    assert "People who asked for help" not in (await client.get(host_path(f))).text


async def test_token_endpoint_for_the_personal_page(client, db):
    f, members = await running(db)
    path = f"{BASE}/{f.slug}/me/{tokens.member_token(members[0].id)}/stuck"
    r = await client.post(path)
    assert r.status_code == 200 and r.json() == {"ok": True}
    again = await client.post(path)
    assert again.status_code == 429 and again.json()["detail"]["code"] == "rate_limited" and again.json()["detail"]["retry_after"] > 0
    assert (await client.post(f"{BASE}/{f.slug}/me/{'y' * 22}/stuck")).status_code == 403
    assert len((await meetings.host_view(db, f))["stuck"]) == 1


async def test_personal_page_shows_the_button_only_when_in_a_circle(client, db):
    f, members = await running(db)
    html = (await client.get(f"/m/{f.slug}/me/{tokens.member_token(members[0].id)}")).text
    assert 'data-action="stuck"' in html and "Ask the host for help" in html
    t = datetime.now(timezone.utc)
    f2 = await make_meeting(db, name="Later", start=t + 3 * DAY, now=t)
    m2 = (await sign_up_many(db, f2, 1, t))[0]
    assert 'data-action="stuck"' not in (await client.get(f"/m/{f2.slug}/me/{tokens.member_token(m2.id)}")).text


async def test_guidance_endpoint_for_the_dashboard(client, db):
    f, members = await running(db)
    uid = members[0].user_id
    ok = await client.post("/api/v1/guidance/stuck", json={"user_id": uid, "fractal_id": f.id})
    assert ok.status_code == 200 and ok.json()["ok"] is True and "host" in ok.json()["message"]
    limited = await client.post("/api/v1/guidance/stuck", json={"user_id": uid, "fractal_id": f.id})
    assert limited.status_code == 429 and limited.json()["detail"]["code"] == "rate_limited"
    assert (await client.post("/api/v1/guidance/stuck", json={"user_id": 99999, "fractal_id": f.id})).status_code == 404
    assert (await client.post("/api/v1/guidance/stuck", json={"user_id": uid, "fractal_id": 99999})).status_code == 404
    stranger = User(username="S", telegram_id="web-s-1")
    db.add(stranger)
    await db.commit()
    assert (await client.post("/api/v1/guidance/stuck", json={"user_id": stranger.id, "fractal_id": f.id})).status_code == 403
    assert (await client.post("/api/v1/guidance/stuck", json={})).status_code == 422


async def test_stuck_message_text():
    from services.messages import render
    msg = render("stuck", {"name": "Town hall", "person_name": "Ann", "circle_number": "3", "host_url": "https://x.example/m/a/host/t"})
    assert "Ann in Circle 3" in msg.text and msg.link == "https://x.example/m/a/host/t"
    assert "Someone needs help" in msg.subject
