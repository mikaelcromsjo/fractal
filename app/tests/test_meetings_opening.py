"""The opening session: state machine with a fake clock, host "Start circles now", create-time validation,
the personal page (iframe, CSP, escaping) and the host page."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from infrastructure.models import Fractal, Group, GroupMember, Round
from meeting_helpers import DAY, HOUR, MINUTE, START, make_meeting, outbox, sent_kinds, sign_up_many, statuses
from routers import meeting_pages
from services import meeting_service as meetings, tokens

pytestmark = pytest.mark.asyncio

YT = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
BASE = "/api/v1/meetings"


async def opening_meeting(db, people=6, minutes=10, kind="recorded", url=YT, min_participants=2, **kw):
    f = await make_meeting(db, opening={"url": url, "minutes": minutes, "kind": kind}, group_size=3,
                           min_participants=min_participants, host_email="host@example.com", **kw)
    members = await sign_up_many(db, f, people, START - 10 * DAY)
    return f, members


async def check_in(db, f, members, at=None):
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=at or START - 10 * MINUTE)


async def rounds_of(db, f):
    return list((await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().all())


async def circle_member_ids(db, f):
    rows = (await db.execute(select(GroupMember.user_id).join(Group, Group.id == GroupMember.group_id)
                             .where(Group.fractal_id == f.id))).all()
    return {r[0] for r in rows}


# ---------------------------------------------------------------- the state machine

async def test_opening_runs_first_and_circles_form_when_it_ends(db):
    f, members = await opening_meeting(db)
    await check_in(db, f, members[:5])                                  # 5 of 6 check in
    await meetings.run_schedule(db, START - 5 * MINUTE)
    await db.refresh(f)
    assert f.status == "checkin" and meetings.opening_started_at(f) is None

    await meetings.run_schedule(db, START)                              # start time: the opening begins
    await db.refresh(f)
    assert f.status == "opening"
    assert meetings.opening_started_at(f) == START and meetings.opening_ends_at(f) == START + 10 * MINUTE
    assert await rounds_of(db, f) == []                                 # no Circles yet
    assert await statuses(db, f) == ["confirmed"] * 5 + ["signed_up"]  # the sixth is still allowed to check in (grace)
    kinds = await sent_kinds(db, f)
    assert "opening_started" in kinds and "started" not in kinds

    await meetings.run_schedule(db, START + 10 * MINUTE - timedelta(seconds=1))   # one second early
    await db.refresh(f)
    assert f.status == "opening" and await rounds_of(db, f) == []

    await meetings.run_schedule(db, START + 10 * MINUTE)                # minutes elapsed
    await db.refresh(f)
    assert f.status == "open"
    rounds = await rounds_of(db, f)
    assert len(rounds) == 1 and meetings._aware(rounds[0].started_at) == START + 10 * MINUTE
    assert len(await circle_member_ids(db, f)) == 5
    assert await statuses(db, f) == ["confirmed"] * 5 + ["no_show"]
    assert (await sent_kinds(db, f)).count("started") == 5              # one per checked-in person (email channel)


async def test_opening_started_message_goes_to_checked_in_people_only_and_once(db):
    f, members = await opening_meeting(db)
    await check_in(db, f, members[:4])
    await meetings.run_schedule(db, START)
    await meetings.run_schedule(db, START)                              # poller restart
    await meetings.run_schedule(db, START + MINUTE)
    mails = [m for m in await outbox(db) if m.subject.startswith("Live now")]
    assert len(mails) == 4
    assert all("opening" in m.body_text.lower() and "/me/" in m.body_text for m in mails)
    assert "10 minutes" in mails[0].body_text
    for m in members[4:]:
        user_mails = await sent_kinds(db, f, m.user_id)
        assert "opening_started" not in user_mails


async def test_started_message_comes_when_circles_form_not_at_the_opening_start(db):
    f, members = await opening_meeting(db)
    await check_in(db, f, members)
    await meetings.run_schedule(db, START)
    assert not [m for m in await outbox(db) if m.subject.startswith("Started")]
    await meetings.run_schedule(db, START + 10 * MINUTE)
    started = [m for m in await outbox(db) if m.subject.startswith("Started")]
    assert len(started) == 6
    text = started[0].body_text
    assert re.search(r"You are in Circle \d of 2, with \w+ and \w+", text)      # circle number + the other first names
    assert "This round ends" in text and "write one idea" in text                # the deadline and the first step


async def test_late_checkin_during_the_opening_is_sorted_with_everybody(db):
    f, members = await opening_meeting(db)
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START)
    await meetings.check_in(db, f, members[5], "confirm", now=START + 3 * MINUTE)    # inside the 5-minute grace
    await meetings.run_schedule(db, START + 4 * MINUTE)                             # gets the opening message on the next tick
    assert "opening_started" in await sent_kinds(db, f, members[5].user_id)
    await meetings.run_schedule(db, START + 10 * MINUTE)
    assert len(await circle_member_ids(db, f)) == 6


async def test_checkin_closes_five_minutes_after_the_start_even_during_the_opening(db):
    f, members = await opening_meeting(db, minutes=30)
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START)
    with pytest.raises(meetings.CheckinClosed):
        await meetings.check_in(db, f, members[5], "confirm", now=START + 6 * MINUTE)
    view = await meetings.member_view(db, f, members[5], now=START + 6 * MINUTE)
    assert view["ui_state"] == "no_show"
    view = await meetings.member_view(db, f, members[5], now=START + 2 * MINUTE)
    assert view["ui_state"] == "checkin"                                           # still allowed: the big button is shown


async def test_host_can_start_circles_now_and_pressing_twice_is_harmless(db):
    f, members = await opening_meeting(db, minutes=30)
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START)
    now = START + 2 * MINUTE
    await meetings.start_circles(db, f, now=now)
    await db.refresh(f)
    assert f.status == "open"
    assert meetings._aware((await rounds_of(db, f))[0].started_at) == now          # round time counts from the button
    assert len(await circle_member_ids(db, f)) == 5
    with pytest.raises(meetings.Conflict):
        await meetings.start_circles(db, f, now=now + MINUTE)                       # second press
    await meetings.run_schedule(db, START + 30 * MINUTE)                            # the old end time passes: nothing happens
    assert len(await rounds_of(db, f)) == 1 and len(await circle_member_ids(db, f)) == 5
    assert (await sent_kinds(db, f)).count("started") >= 1


async def test_start_circles_is_only_for_a_running_opening(db):
    f, members = await opening_meeting(db)
    await check_in(db, f, members)
    with pytest.raises(meetings.Conflict):
        await meetings.start_circles(db, f)                     # still waiting
    f2 = await make_meeting(db, name="No opening", min_participants=2)
    with pytest.raises(meetings.Conflict):
        await meetings.start_circles(db, f2)


async def test_start_circles_needs_somebody_who_checked_in(db):
    f, members = await opening_meeting(db, min_participants=1)
    await check_in(db, f, members[:1])
    await meetings.run_schedule(db, START)
    await meetings.check_in(db, f, members[0], "decline", now=START + MINUTE)
    with pytest.raises(meetings.Conflict):
        await meetings.start_circles(db, f, now=START + 2 * MINUTE)


async def test_cancel_during_the_opening(db):
    f, members = await opening_meeting(db, minutes=30)
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START)
    await meetings.cancel(db, f)
    await db.refresh(f)
    assert f.status == "cancelled"
    assert "cancelled" in await sent_kinds(db, f)
    await meetings.run_schedule(db, START + 31 * MINUTE)       # the poller ignores it from now on
    await db.refresh(f)
    assert f.status == "cancelled" and await rounds_of(db, f) == []
    with pytest.raises(meetings.Conflict):
        await meetings.start_circles(db, f)


async def test_postpone_is_not_offered_during_the_opening(db):
    f, members = await opening_meeting(db, minutes=30)
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START)
    with pytest.raises(meetings.Conflict):
        await meetings.postpone(db, f, START + 7 * DAY, now=START + MINUTE)
    hv = await meetings.host_view(db, f, now=START + MINUTE)
    assert hv["can"] == {"start": False, "postpone": False, "cancel": True, "message": True, "start_circles": True}


async def test_too_few_checked_in_postpones_before_any_opening(db):
    f, members = await opening_meeting(db, min_participants=4)
    await check_in(db, f, members[:3])
    await meetings.run_schedule(db, START)
    await db.refresh(f)
    assert f.status == "postponed" and meetings.opening_started_at(f) is None
    assert "opening_started" not in await sent_kinds(db, f)


async def test_people_declining_during_the_opening_can_still_postpone_at_its_end(db):
    f, members = await opening_meeting(db, min_participants=4)
    await check_in(db, f, members[:4])
    await meetings.run_schedule(db, START)
    await meetings.check_in(db, f, members[0], "decline", now=START + MINUTE)
    await meetings.run_schedule(db, START + 10 * MINUTE)
    await db.refresh(f)
    assert f.status == "postponed" and meetings.opening_started_at(f) is None       # the opening starts afresh at a new time
    assert await rounds_of(db, f) == []


async def test_host_start_now_begins_with_the_opening(db):
    f, members = await opening_meeting(db, minutes=15)
    await check_in(db, f, members[:4], at=START - 40 * MINUTE)
    now = START - 30 * MINUTE
    await meetings.host_start(db, f, now=now)
    await db.refresh(f)
    assert f.status == "opening" and meetings.opening_ends_at(f) == now + 15 * MINUTE
    assert await rounds_of(db, f) == []


async def test_after_downtime_the_opening_starts_when_the_poller_comes_back(db):
    f, members = await opening_meeting(db)
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START + 40 * MINUTE)       # server was down through the whole slot
    await db.refresh(f)
    assert f.status == "opening" and meetings.opening_started_at(f) == START + 40 * MINUTE   # nobody misses the video
    await meetings.run_schedule(db, START + 50 * MINUTE)
    await db.refresh(f)
    assert f.status == "open"


async def test_a_stored_address_that_is_no_longer_acceptable_skips_the_opening(db):
    f, members = await opening_meeting(db)
    meta = dict(f.meta)
    meta["opening"] = {**meta["opening"], "url": "https://evil.example/watch?v=dQw4w9WgXcQ"}   # hand-edited database
    f.meta = meta
    await db.commit()
    await check_in(db, f, members[:5])
    await meetings.run_schedule(db, START)
    await db.refresh(f)
    assert f.status == "open" and not meetings.has_opening(f)


async def test_meeting_without_opening_is_unchanged(db):
    f = await make_meeting(db, group_size=3, min_participants=2)
    members = await sign_up_many(db, f, 6, START - 10 * DAY)
    await check_in(db, f, members)
    await meetings.run_schedule(db, START)
    await db.refresh(f)
    assert f.status == "open" and "opening_started" not in await sent_kinds(db, f)


# ---------------------------------------------------------------- validation at create time

async def test_opening_defaults_and_stored_shape(db):
    f = await make_meeting(db, opening={"url": "https://youtu.be/dQw4w9WgXcQ"})
    cfg = meetings.meeting_config(f)["opening"]
    assert cfg["minutes"] == 10 and cfg["kind"] == "recorded" and cfg["started_at"] is None
    live = await make_meeting(db, opening={"url": YT, "minutes": 120, "kind": "live"})
    assert meetings.meeting_config(live)["opening"]["kind"] == "live"
    none = await make_meeting(db, opening={"url": "", "minutes": 0})
    assert meetings.meeting_config(none)["opening"]["url"] is None and not meetings.has_opening(none)


@pytest.mark.parametrize("opening,field", [
    ({"url": "https://evil.example/x"}, "opening"),
    ({"url": "javascript:alert(1)"}, "opening"),
    ({"url": "https://youtube.com.evil.io/watch?v=dQw4w9WgXcQ"}, "opening"),
    ({"url": "https://youtube.com@evil.io/watch?v=dQw4w9WgXcQ"}, "opening"),
    ({"url": "http://www.youtube.com/watch?v=dQw4w9WgXcQ"}, "opening"),
    ({"url": YT, "kind": "podcast"}, "opening"),
    ({"url": YT, "minutes": 0}, "opening_minutes"),
    ({"url": YT, "minutes": 121}, "opening_minutes"),
    ({"url": YT, "minutes": -5}, "opening_minutes"),
    ({"url": YT, "minutes": "ten"}, "opening_minutes"),
    ({"url": YT, "minutes": True}, "opening_minutes"),
])
async def test_create_refuses_bad_openings_with_a_clear_422(client, opening, field):
    start = (datetime.now(timezone.utc) + 3 * DAY).isoformat()
    r = await client.post(f"{BASE}/", json={"name": "X", "start_at": start, "opening": opening},
                          headers={"x-forwarded-for": "9.9.9.9"})
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "invalid" and detail["field"] == field and len(detail["message"]) > 20
    if field == "opening" and "kind" not in opening:
        assert "YouTube or Vimeo" in detail["message"] or "https://" in detail["message"]


async def test_create_accepts_a_good_opening(client):
    start = (datetime.now(timezone.utc) + 3 * DAY).isoformat()
    r = await client.post(f"{BASE}/", json={"name": "X", "start_at": start,
                                            "opening": {"url": "https://vimeo.com/76979871", "minutes": 25, "kind": "recorded"}},
                          headers={"x-forwarded-for": "9.9.9.9"})
    assert r.status_code == 201
    info = (await client.get(f"{BASE}/{r.json()['slug']}")).json()
    assert info["opening"] == {"enabled": True}


async def test_form_page_has_the_opening_fields(client):
    html = (await client.get("/m/new")).text
    for needle in ('id="f-opening"', 'name="opening-kind"', 'value="live"', 'id="f-opening-min"', 'max="120"', 'value="10"'):
        assert needle in html
    assert "YouTube or Vimeo" in html


# ---------------------------------------------------------------- the personal page

def real_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


async def live_opening(db, kind="recorded", url=YT, people=4, minutes=10, started_ago=90):
    """A meeting whose opening began `started_ago` seconds ago (real clock), 4 people checked in."""
    t = real_now()
    f = await make_meeting(db, start=t - timedelta(seconds=started_ago), now=t - 3 * DAY, min_participants=2,
                           group_size=3, opening={"url": url, "minutes": minutes, "kind": kind}, host_email="host@example.com")
    members = await sign_up_many(db, f, people, t - 2 * DAY)
    await check_in(db, f, members, at=t - timedelta(seconds=started_ago) - 5 * MINUTE)
    await meetings.run_schedule(db, t - timedelta(seconds=started_ago))
    await db.refresh(f)
    assert f.status == "opening"
    return f, members


def me(f, m):
    return f"/m/{f.slug}/me/{tokens.member_token(m.id)}"


async def test_personal_page_shows_the_embed_with_a_late_arrivers_offset(client, db):
    f, members = await live_opening(db, started_ago=90)
    r = await client.get(me(f, members[0]))
    assert r.status_code == 200 and 'data-state="opening"' in r.text
    src = re.search(r'<iframe id="opening-frame" src="([^"]+)"', r.text).group(1).replace("&amp;", "&")
    assert src.startswith("https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ?")
    start = int(re.search(r"start=(\d+)", src).group(1))
    assert 90 <= start <= 100
    html = r.text
    assert 'allow="autoplay; fullscreen' in html and "allowfullscreen" in html
    assert 'sandbox="allow-scripts allow-same-origin' in html and "allow-top-navigation" not in html
    assert 'referrerpolicy="strict-origin-when-cross-origin"' in html
    assert 'href="https://www.youtube.com/watch?v=dQw4w9WgXcQ" target="_blank" rel="noopener noreferrer"' in html
    assert re.search(r'class="countdown" data-to="[^"]+"', html)             # time until the Circles form
    csp = r.headers["content-security-policy"]
    frame_src = next(p for p in csp.split("; ") if p.startswith("frame-src "))
    assert "youtube-nocookie.com" in frame_src and "player.vimeo.com" in frame_src and "default-src 'self'" in csp
    assert r.headers["cache-control"] == "no-store"
    # nothing but the id reached the iframe
    assert "list=" not in src and "evil" not in src


async def test_live_stream_has_no_offset(client, db):
    f, members = await live_opening(db, kind="live", started_ago=300)
    html = (await client.get(me(f, members[0]))).text
    src = re.search(r'<iframe id="opening-frame" src="([^"]+)"', html).group(1)
    assert "start=" not in src and "autoplay=1" in src


async def test_vimeo_opening(client, db):
    f, members = await live_opening(db, url="https://vimeo.com/76979871/abcdef1234", started_ago=60)
    html = (await client.get(me(f, members[0]))).text
    src = re.search(r'<iframe id="opening-frame" src="([^"]+)"', html).group(1).replace("&amp;", "&")
    assert src.startswith("https://player.vimeo.com/video/76979871?h=abcdef1234") and re.search(r"#t=\d+s$", src)


async def test_page_for_a_hostile_stored_address_has_no_iframe(client, db):
    f, members = await live_opening(db)
    meta = dict(f.meta)
    meta["opening"] = {**meta["opening"], "url": "javascript:alert(1)"}
    f.meta = meta
    await db.commit()
    html = (await client.get(me(f, members[0]))).text
    assert "<iframe" not in html and "javascript:" not in html
    assert "Your host will tell you where to watch" in html


async def test_only_checked_in_people_get_the_embed(client, db):
    t = real_now()
    f = await make_meeting(db, start=t - timedelta(seconds=30), now=t - 3 * DAY, min_participants=1,
                           opening={"url": YT, "minutes": 10, "kind": "recorded"})
    members = await sign_up_many(db, f, 3, t - 2 * DAY)
    await check_in(db, f, members[:2], at=t - 10 * MINUTE)
    await meetings.run_schedule(db, t - timedelta(seconds=30))
    html = (await client.get(me(f, members[2]))).text           # signed up, did not check in; grace still open
    assert "<iframe" not in html and 'data-state="checkin"' in html
    assert 'data-state="opening"' in (await client.get(me(f, members[0]))).text


async def test_json_api_state_for_the_opening(client, db):
    f, members = await live_opening(db, started_ago=30)
    r = await client.get(f"{BASE}/{f.slug}/me/{tokens.member_token(members[0].id)}")
    body = r.json()
    assert body["ui_state"] == "opening" and body["opening"]["active"] and body["opening"]["embed"]["src"].startswith("https://www.youtube-nocookie.com/")
    assert body["opening"]["minutes"] == 10 and body["opening"]["kind"] == "recorded"
    # the screen signature does not change while the video plays (the page would reload the iframe)
    again = (await client.get(f"{BASE}/{f.slug}/me/{tokens.member_token(members[0].id)}")).json()
    assert body["ui_sig"] == again["ui_sig"]


async def test_the_page_changes_to_started_when_circles_form(client, db):
    f, members = await live_opening(db, started_ago=30)
    path = me(f, members[0])
    before = (await client.get(f"{BASE}/{f.slug}/me/{tokens.member_token(members[0].id)}")).json()["ui_sig"]
    await meetings.start_circles(db, f)
    html = (await client.get(path)).text
    assert 'data-state="started"' in html and "<iframe" not in html and "Your Circle:" in html
    after = (await client.get(f"{BASE}/{f.slug}/me/{tokens.member_token(members[0].id)}")).json()["ui_sig"]
    assert before != after


async def test_hostile_meeting_name_is_escaped_in_the_iframe_title(client, db):
    t = real_now()
    f = await make_meeting(db, name='"><script>alert(1)</script>', start=t - timedelta(seconds=30), now=t - 3 * DAY,
                           min_participants=1, opening={"url": YT, "minutes": 10, "kind": "recorded"})
    members = await sign_up_many(db, f, 1, t - 2 * DAY)
    await check_in(db, f, members, at=t - 10 * MINUTE)
    await meetings.run_schedule(db, t - timedelta(seconds=30))
    html = (await client.get(me(f, members[0]))).text
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html


async def test_invite_page_says_started_during_the_opening(client, db):
    f, members = await live_opening(db)
    html = (await client.get(f"/m/{f.slug}")).text
    assert "has already started" in html and "sign-up is closed" in html


# ---------------------------------------------------------------- the host page and API

def host_path(f):
    return f"/m/{f.slug}/host/{tokens.host_token(f.id)}"


async def test_host_page_shows_start_circles_now_only_during_the_opening(client, db):
    f, members = await live_opening(db)
    html = (await client.get(host_path(f))).text
    assert 'data-host="start_circles"' in html and "Start circles now" in html
    assert re.search(r'data-host="start_circles"\s+data-confirm="Make the Circles now with the 4 people', html)
    assert 'data-host="cancel"' in html and 'data-host="postpone"' not in html and 'data-host="start"' not in html
    assert "The opening is on" in html and 'class="countdown"' in html
    await meetings.start_circles(db, f)
    html = (await client.get(host_path(f))).text
    assert "start_circles" not in html and "Start circles now" not in html


async def test_host_page_before_the_start_mentions_the_opening_comes_first(client, db):
    t = real_now()
    f = await make_meeting(db, start=t + 30 * MINUTE, now=t - 3 * DAY, opening={"url": YT, "minutes": 10})
    html = (await client.get(host_path(f))).text
    assert "The opening video starts first" in html and "start_circles" not in html


async def test_host_api_start_circles(client, db):
    f, members = await live_opening(db)
    token = tokens.host_token(f.id)
    assert (await client.post(f"{BASE}/{f.slug}/host/{'x' * 22}/start_circles")).status_code == 403
    r = await client.post(f"{BASE}/{f.slug}/host/{token}/start_circles")
    assert r.status_code == 200 and r.json()["status"] == "open" and r.json()["can"]["start_circles"] is False
    again = await client.post(f"{BASE}/{f.slug}/host/{token}/start_circles")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "wrong_state"


async def test_host_api_cancel_during_the_opening(client, db):
    f, members = await live_opening(db)
    r = await client.post(f"{BASE}/{f.slug}/host/{tokens.host_token(f.id)}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"


# ---------------------------------------------------------------- the waiting room

async def waiting_page(client, db, **kw):
    t = real_now()
    f = await make_meeting(db, start=t + 30 * MINUTE, now=t - 3 * DAY, **kw)
    m = (await sign_up_many(db, f, 1, t - 2 * DAY))[0]
    await meetings.check_in(db, f, m, "confirm", now=t)
    return f, m, (await client.get(me(f, m))).text


async def test_waiting_room_has_how_it_works_and_the_practice_link(client, db):
    f, m, html = await waiting_page(client, db)
    assert 'data-state="waiting"' in html
    howto = re.search(r'<div id="waiting-howto"[^>]*>(.*?)</div>\s*</div>', html, re.S).group(1)
    assert len(re.findall(r"<li>", howto)) == 4 and "about 7 people" in howto
    assert "One sentence is enough" in howto and "1st choice" in howto and "2nd" in howto and "3rd" in howto
    assert "opening video" not in howto
    practice = re.search(r'<div id="waiting-practice"[^>]*>(.*?)</div>\s*</div>', html, re.S).group(1)
    assert 'href="/api/v1/fractals/16/tree_view"' in practice and "2-minute" in practice
    for jargon in ("Gold", "Silver", "Bronze"):
        assert jargon not in html


async def test_practice_link_is_the_dashboards_demo(client):
    dash = (await client.get("/app")).text
    assert meeting_pages.DEMO_URL in dash                        # the dashboard's demo button opens the same page


async def test_waiting_room_mentions_the_opening_when_there_is_one(client, db):
    f, m, html = await waiting_page(client, db, opening={"url": YT, "minutes": 10})
    assert "after a short opening video" in html


async def test_video_hint_only_when_video_is_set_and_switched_on(client, db, monkeypatch, jitsi):
    video = {"provider": "jitsi", "rounds": "all"}
    _, _, html = await waiting_page(client, db, video={"provider": "none", "rounds": "all"})
    assert "waiting-video" not in html and "Test your connection" not in html
    monkeypatch.setattr(meeting_pages, "VIDEO_COMING_SOON", True)
    _, _, html = await waiting_page(client, db, video=video, name="B")
    assert "Test your connection" not in html                    # provider set, but video is not live yet: no false promise
    monkeypatch.setattr(meeting_pages, "VIDEO_COMING_SOON", False)
    _, _, html = await waiting_page(client, db, video=video, name="C")
    assert 'id="waiting-video"' in html and "Test your connection" in html and "<b>Allow</b>" in html
    _, _, html = await waiting_page(client, db, video={"provider": "none", "rounds": "all"}, name="D")
    assert "Test your connection" not in html
