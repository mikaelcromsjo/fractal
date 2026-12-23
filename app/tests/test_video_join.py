"""Video per Circle through the real app: who may get a call token, what the pages and headers say.

Meetings are built with the service layer at "now" (real clock, started a minute ago) because the HTTP endpoints
use the real clock. Jitsi is configured with dummy values by the `jitsi` fixture (tests/conftest.py); the real
secret is never used here.
"""
import base64
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from config.settings import settings
from infrastructure.models import Group, GroupMember, Round
from meeting_helpers import HOUR, MINUTE, make_meeting, sign_up
from routers import meetings_router
from services import guidance, meeting_service as meetings, tokens, video

pytestmark = pytest.mark.asyncio

JITSI = {"provider": "jitsi", "rounds": "all", "link": None}
LINK = {"provider": "link", "rounds": "all", "link": "https://meet.google.com/abc-defg-hij"}


def real_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


def me(f, member):
    return f"/m/{f.slug}/me/{tokens.member_token(member.id)}"


def api_me(f, member):
    return f"/api/v1/meetings/{f.slug}/me/{tokens.member_token(member.id)}"


def claims_of(token):
    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


async def video_meeting(db, cfg=JITSI, *, people=6, group_size=3, round_time=30, started_ago=1):
    """Started `started_ago` minutes ago; `people` checked in and sorted; plus Cy (no_show) and Dee (declined)."""
    t = real_now()
    f = await make_meeting(db, start=t - started_ago * MINUTE, now=t - 2 * HOUR, group_size=group_size,
                           min_participants=2, round_time=round_time, video=cfg)
    members = {}
    for i in range(people):
        members[f"p{i}"] = await sign_up(db, f, f"p{i}@example.com", t - 90 * MINUTE, name=f"Person{i} Surname")
    members["cy"] = await sign_up(db, f, "cy@example.com", t - 90 * MINUTE, name="Cy Never")
    members["dee"] = await sign_up(db, f, "dee@example.com", t - 90 * MINUTE, name="Dee No")
    for i in range(people):
        await meetings.check_in(db, f, members[f"p{i}"], "confirm", now=t - (started_ago + 5) * MINUTE)
    await meetings.check_in(db, f, members["dee"], "decline", now=t - (started_ago + 5) * MINUTE)
    await meetings.run_schedule(db, t - (started_ago - 1) * MINUTE)      # the round starts a minute after the start
    await db.refresh(f)
    assert f.status == "open"
    return f, members


async def group_of(db, member):
    return (await db.execute(select(Group).join(GroupMember, GroupMember.group_id == Group.id).where(
        GroupMember.user_id == member.user_id).order_by(Group.id.desc()))).scalars().first()


async def post_video(client, f, member):
    return await client.post(api_me(f, member) + "/video")


# ---------------------------------------------------------------- who gets a token

async def test_a_circle_member_gets_a_token_for_their_own_room(client, db, jitsi):
    f, m = await video_meeting(db)
    r = await post_video(client, f, m["p0"])
    assert r.status_code == 200, r.text
    d = r.json()
    group = await group_of(db, m["p0"])
    assert d["ready"] is True and d["provider"] == "jitsi" and d["domain"] == jitsi.domain
    assert d["room"] == video.room_name(f.id, 0, group.id)
    claims = claims_of(d["jwt"])
    assert claims["room"] == d["room"] and claims["iss"] == claims["aud"] == "fractal"
    assert claims["context"]["user"]["name"] == "Person0"                 # first name only
    rnd = await db.get(Round, group.round_id)
    ends = rnd.started_at + timedelta(minutes=30)
    assert claims["exp"] == int((ends + timedelta(minutes=15)).timestamp())
    assert d["join_url"] == f"https://{jitsi.domain}/{d['room']}?jwt={d['jwt']}"
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"


async def test_circle_mates_share_a_room_and_other_circles_get_another(client, db, jitsi):
    f, m = await video_meeting(db, people=6, group_size=3)
    rooms = {}
    for key in ("p0", "p1", "p2", "p3", "p4", "p5"):
        rooms[key] = (await post_video(client, f, m[key])).json()["room"]
    by_group = {}
    for key, room in rooms.items():
        by_group.setdefault((await group_of(db, m[key])).id, set()).add(room)
    assert len(by_group) == 2 and all(len(r) == 1 for r in by_group.values())      # one room per Circle
    assert len({next(iter(r)) for r in by_group.values()}) == 2                    # and the two rooms differ
    # asking again returns the same room (deterministic), with a fresh token
    again = (await post_video(client, f, m["p0"])).json()
    assert again["room"] == rooms["p0"]


async def test_a_person_cannot_ask_for_another_circles_room(client, db, jitsi):
    """The endpoint takes no room or circle input at all: the room is derived from who the personal link belongs to."""
    f, m = await video_meeting(db)
    mine = await group_of(db, m["p0"])
    other_group = None
    for key in ("p1", "p2", "p3", "p4", "p5"):
        g = await group_of(db, m[key])
        if g.id != mine.id:
            other_group = g
    assert other_group is not None
    r = await client.post(api_me(f, m["p0"]) + "/video", json={"room": video.room_name(f.id, 0, other_group.id),
                                                               "group_id": other_group.id})
    assert r.json()["room"] == video.room_name(f.id, 0, mine.id)


async def test_wrong_token_and_other_meetings_token_get_nothing(client, db, jitsi):
    f, m = await video_meeting(db)
    other, om = await video_meeting(db)
    for url in (f"/api/v1/meetings/{f.slug}/me/{'x' * 32}/video",
                f"/api/v1/meetings/{f.slug}/me/{tokens.member_token(om['p0'].id)}/video",     # a token of another meeting
                f"/api/v1/meetings/{f.slug}/me/{tokens.host_token(f.id)}/video",             # the host token is not a person
                f"/api/v1/meetings/nosuchslug/me/{tokens.member_token(m['p0'].id)}/video"):
        r = await client.post(url)
        assert r.status_code in (403, 404), url
        assert "jwt" not in r.text and "eyJ" not in r.text


async def test_no_show_declined_and_unsorted_people_get_nothing(client, db, jitsi):
    f, m = await video_meeting(db)
    for key in ("cy", "dee"):
        r = await post_video(client, f, m[key])
        assert r.status_code == 403 and r.json()["detail"]["code"] == "not_in_circle", key
        assert "jwt" not in r.text


async def test_nothing_before_the_meeting_has_started(client, db, jitsi):
    t = real_now()
    f = await make_meeting(db, start=t + 30 * MINUTE, now=t - 3 * 24 * HOUR, video=JITSI)
    ann = await sign_up(db, f, "ann@example.com", t - 2 * 24 * HOUR, name="Ann Lee")
    await meetings.check_in(db, f, ann, "confirm", now=t)          # checked in, waiting for the start
    r = await post_video(client, f, ann)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "not_in_circle" and "jwt" not in r.text


async def test_a_round_after_video_rounds_has_no_call(client, db, jitsi):
    f, m = await video_meeting(db, {"provider": "jitsi", "rounds": 1, "link": None})
    ann = m["p0"]
    assert (await post_video(client, f, ann)).status_code == 200            # round 1: yes
    # Ann is promoted: a second round (level 1) with her in a new Circle
    r1 = Round(fractal_id=f.id, level=1, started_at=real_now(), status="open")
    db.add(r1)
    await db.commit()
    g1 = Group(round_id=r1.id, fractal_id=f.id, level=1)
    db.add(g1)
    await db.commit()
    db.add(GroupMember(group_id=g1.id, user_id=ann.user_id))
    await db.commit()
    r = await post_video(client, f, ann)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "video_unavailable" and "jwt" not in r.text
    view = (await client.get(api_me(f, ann))).json()
    assert view["circle"]["round_level"] == 1 and view["video"]["enabled"] is False


async def test_the_second_round_gets_its_own_room_when_video_covers_it(client, db, jitsi):
    f, m = await video_meeting(db, {"provider": "jitsi", "rounds": 2, "link": None})
    first = (await post_video(client, f, m["p0"])).json()["room"]
    r1 = Round(fractal_id=f.id, level=1, started_at=real_now(), status="open")
    db.add(r1)
    await db.commit()
    g1 = Group(round_id=r1.id, fractal_id=f.id, level=1)
    db.add(g1)
    await db.commit()
    db.add(GroupMember(group_id=g1.id, user_id=m["p0"].user_id))
    await db.commit()
    second = (await post_video(client, f, m["p0"])).json()
    assert second["room"] == video.room_name(f.id, 1, g1.id) and second["room"] != first and "-r1-" in second["room"]


async def test_a_round_that_ended_long_ago_gets_no_token(client, db, jitsi):
    f, m = await video_meeting(db, round_time=5, started_ago=40)      # ended 35 minutes ago: past the 15 minute grace
    r = await post_video(client, f, m["p0"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "round_over" and "jwt" not in r.text
    view = (await client.get(api_me(f, m["p0"]))).json()
    assert view["video"]["enabled"] is False
    f2, m2 = await video_meeting(db, round_time=5, started_ago=12)    # ended 7 minutes ago: still inside the grace
    assert (await post_video(client, f2, m2["p0"])).status_code == 200


async def test_a_meeting_without_video_gives_no_token(client, db, jitsi):
    f, m = await video_meeting(db, {"provider": "none", "rounds": "all", "link": None})
    r = await post_video(client, f, m["p0"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "video_unavailable" and "jwt" not in r.text


async def test_while_jitsi_is_starting_the_answer_has_no_token(client, db, jitsi):
    f, m = await video_meeting(db, {"provider": "jitsi", "rounds": "all", "link": "https://meet.google.com/abc-defg-hij"})
    jitsi.up = False
    r = await post_video(client, f, m["p0"])
    d = r.json()
    assert r.status_code == 200 and d["ready"] is False and "jwt" not in d and "room" not in d
    assert d["link"] == "https://meet.google.com/abc-defg-hij"               # the 90 second fallback
    jitsi.up = True
    assert (await post_video(client, f, m["p0"])).json()["ready"] is True


async def test_link_provider_returns_the_plain_link_and_no_token(client, db, jitsi):
    f, m = await video_meeting(db, LINK)
    d = (await post_video(client, f, m["p0"])).json()
    assert d["provider"] == "link" and d["join_url"] == LINK["link"] and d["jwt"] is None and d["room"] is None


async def test_the_video_endpoint_is_rate_limited_per_person(client, db, jitsi, monkeypatch):
    f, m = await video_meeting(db)
    monkeypatch.setattr(meetings_router, "video_limiter", meetings_router.SlidingWindowLimiter(3, 600))
    codes = [(await post_video(client, f, m["p0"])).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert (await post_video(client, f, m["p1"])).status_code == 200          # someone else is not affected


# ---------------------------------------------------------------- Jitsi not configured: nothing crashes

async def test_a_stored_jitsi_meeting_on_a_server_without_jitsi_uses_the_link_or_nothing(client, db, jitsi, monkeypatch):
    f, m = await video_meeting(db, {"provider": "jitsi", "rounds": "all", "link": "https://meet.google.com/abc-defg-hij"})
    f2, m2 = await video_meeting(db, JITSI)
    monkeypatch.setattr(settings, "JITSI_DOMAIN", "")                  # the server lost its Jitsi settings after creation
    monkeypatch.setattr(settings, "JITSI_JWT_SECRET", "")
    page = await client.get(me(f, m["p0"]))
    assert page.status_code == 200 and 'id="join-link"' in page.text and "meet.google.com" in page.text
    d = (await post_video(client, f, m["p0"])).json()
    assert d["provider"] == "link" and d["jwt"] is None
    page2 = await client.get(me(f2, m2["p0"]))
    assert page2.status_code == 200 and 'id="join-call"' not in page2.text and 'id="join-link"' not in page2.text
    r = await post_video(client, f2, m2["p0"])
    assert r.status_code == 409 and r.json()["detail"]["code"] == "video_unavailable"
    host = await client.get(f"/m/{f2.slug}/host/{tokens.host_token(f2.id)}")
    assert host.status_code == 200 and "not available on this server" in host.text


# ---------------------------------------------------------------- what the pages contain

async def test_the_personal_page_has_the_join_button_and_help_but_never_a_token(client, db, jitsi):
    f, m = await video_meeting(db)
    html = (await client.get(me(f, m["p0"]))).text
    assert 'id="join-call"' in html and "Join your Circle&#39;s call" in html.replace("'", "&#39;")
    assert "Your browser will ask to use the camera and microphone. Press Allow." in html
    assert "No camera? You can still listen and use the chat." in html
    assert f'data-domain="{jitsi.domain}"' in html and "Open it in a new tab" in html
    assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}\.", html)                       # no JWT anywhere in the page
    assert "external_api.js" not in html                                          # loaded only when someone presses the button
    assert "script src=\"http" not in html


async def test_people_not_in_the_circle_get_a_page_without_any_call(client, db, jitsi):
    f, m = await video_meeting(db)
    for key in ("cy", "dee"):
        html = (await client.get(me(f, m[key]))).text
        assert 'id="join-call"' not in html and "data-domain" not in html and "Talk with your Circle" not in html
        assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}\.", html)


async def test_the_json_view_and_public_info_never_hold_a_token(client, db, jitsi):
    f, m = await video_meeting(db)
    view = await client.get(api_me(f, m["p0"]))
    block = view.json()["video"]
    assert block["enabled"] and block["provider"] == "jitsi" and block["ready"] is True
    assert block["room"] == video.room_name(f.id, 0, (await group_of(db, m["p0"])).id) and block["join_url"] is None
    for text in (view.text, (await client.get(f"/api/v1/meetings/{f.slug}")).text, (await client.get(f"/m/{f.slug}")).text):
        assert not re.search(r"eyJ[A-Za-z0-9_-]{10,}\.", text)
    # a person without a Circle: the block is off and carries no room
    cy = (await client.get(api_me(f, m["cy"]))).json()["video"]
    assert cy["enabled"] is False and cy["room"] is None


async def test_link_provider_page_shows_a_plain_outbound_link_never_an_embed(client, db, jitsi):
    f, m = await video_meeting(db, LINK)
    html = (await client.get(me(f, m["p0"]))).text
    assert 'id="join-link"' in html and 'href="https://meet.google.com/abc-defg-hij"' in html
    assert 'rel="noopener noreferrer nofollow"' in html and 'target="_blank"' in html
    assert "meet.google.com in a new tab" in html
    assert "<iframe" not in html and 'id="call-frame"' not in html


async def test_hand_edited_hostile_link_in_the_database_is_not_rendered(client, db, jitsi):
    f, m = await video_meeting(db, LINK)
    meta = dict(f.meta)
    meta["video"] = {"provider": "link", "rounds": "all", "link": "javascript:alert(1)"}
    f.meta = meta
    await db.commit()
    html = (await client.get(me(f, m["p0"]))).text
    assert "javascript:" not in html and 'id="join-link"' not in html


async def test_ui_sig_does_not_change_with_video_state(client, db, jitsi):
    f, m = await video_meeting(db)
    sig_up = (await client.get(api_me(f, m["p0"]))).json()["ui_sig"]
    jitsi.up = False
    sig_down = (await client.get(api_me(f, m["p0"]))).json()["ui_sig"]
    await post_video(client, f, m["p0"])
    sig_after = (await client.get(api_me(f, m["p0"]))).json()["ui_sig"]
    assert sig_up == sig_down == sig_after                          # polling must not reload an open call
    html = (await client.get(me(f, m["p0"]))).text
    assert f'data-sig="{sig_up}"' in html


async def test_the_waiting_room_hint_follows_the_provider_really_used(client, db, jitsi):
    t = real_now()
    for cfg, expected in ((JITSI, True), (LINK, True), ({"provider": "none", "rounds": "all", "link": None}, False)):
        f = await make_meeting(db, start=t + 30 * MINUTE, now=t - 3 * 24 * HOUR, video=cfg)
        ann = await sign_up(db, f, "ann@example.com", t - 2 * 24 * HOUR, name="Ann Lee")
        await meetings.check_in(db, f, ann, "confirm", now=t)
        html = (await client.get(me(f, ann))).text
        assert ('id="waiting-video"' in html) is expected, cfg


# ---------------------------------------------------------------- headers

async def test_csp_names_the_jitsi_host_only_on_the_personal_page_and_only_when_configured(client, db, jitsi):
    f, m = await video_meeting(db)
    csp = (await client.get(me(f, m["p0"]))).headers["content-security-policy"]
    parts = {p.split()[0]: p.split()[1:] for p in csp.split("; ")}
    origin = f"https://{jitsi.domain}"
    assert origin in parts["frame-src"] and "https://www.youtube-nocookie.com" in parts["frame-src"]
    assert parts["script-src"] == ["'self'", origin]
    assert parts["connect-src"] == ["'self'", origin, f"wss://{jitsi.domain}"]
    # Phase 5: the page also has default-src 'self' and the rest; only these three are widened, only for Jitsi / the video hosts
    assert parts["default-src"] == ["'self'"] and parts["object-src"] == ["'none'"]
    assert set(parts) >= {"frame-src", "script-src", "connect-src", "default-src", "frame-ancestors"}
    assert "*" not in csp.replace("https://*.telegram.org", "") and "unsafe-eval" not in csp
    assert "unsafe" not in " ".join(parts["script-src"]) and parts["style-src"] == ["'self'", "'unsafe-inline'"]   # style="" attributes only
    for url in ("/m/new", f"/m/{f.slug}", f"/m/{f.slug}/host/{tokens.host_token(f.id)}"):
        assert jitsi.domain not in (await client.get(url)).headers.get("content-security-policy", "")


async def test_csp_without_jitsi_has_no_third_party_but_the_video_hosts(client, db):
    f, m = await video_meeting(db, LINK)
    csp = (await client.get(me(f, m["p0"]))).headers["content-security-policy"]
    assert "meet." not in csp and "script-src 'self';" in csp + ";" and "connect-src 'self'" in csp


async def test_personal_page_still_loads_its_own_script_under_the_csp(client, db, jitsi):
    """script-src 'self' is only safe if the page has no inline script that has to run."""
    f, m = await video_meeting(db)
    html = (await client.get(me(f, m["p0"]))).text
    inline = re.findall(r"<script(?![^>]*\bsrc=)([^>]*)>", html)
    assert all('type="application/json"' in attrs for attrs in inline)
    assert not re.search(r"\son(click|load|submit|error)=", html)


# ---------------------------------------------------------------- the host form and the API

async def test_host_form_disables_jitsi_with_a_plain_note_when_not_configured(client):
    html = (await client.get("/m/new")).text
    assert 'value="jitsi" disabled' in html and "Not switched on on this server yet" in html
    assert 'value="link"' in html and 'id="f-video-link"' in html and 'id="f-video-rounds"' in html
    assert "coming soon" not in html and "Video is not switched on yet" not in html


async def test_host_form_offers_jitsi_when_configured(client, jitsi):
    html = (await client.get("/m/new")).text
    assert 'value="jitsi" disabled' not in html and 'value="jitsi"' in html
    assert "Not switched on on this server yet" not in html


def body(**video_cfg):
    start = (real_now() + timedelta(days=2)).isoformat()
    return {"name": "Video test", "start_at": start, "video": video_cfg}


async def create(client, **video_cfg):
    return await client.post("/api/v1/meetings/", json=body(**video_cfg), headers={"x-forwarded-for": "9.9.9.9"})


async def test_api_refuses_jitsi_when_it_is_not_configured(client):
    r = await create(client, provider="jitsi", rounds="all")
    assert r.status_code == 422
    assert r.json()["detail"]["field"] == "video" and "not switched on" in r.json()["detail"]["message"]


async def test_api_accepts_jitsi_when_configured_and_stores_the_choice(client, db, jitsi):
    r = await create(client, provider="jitsi", rounds=2, link="https://meet.google.com/abc-defg-hij")
    assert r.status_code == 201, r.text
    f = await meetings.get_by_slug(db, r.json()["slug"])
    assert meetings.meeting_config(f)["video"] == {"provider": "jitsi", "rounds": 2, "link": "https://meet.google.com/abc-defg-hij"}


async def test_api_link_provider_needs_a_good_https_link(client):
    assert (await create(client, provider="link", rounds="all")).status_code == 422                       # no link
    assert (await create(client, provider="link", rounds="all", link="")).status_code == 422
    for bad in ("http://example.com/call", "javascript:alert(1)", "data:text/html,x", "https://localhost/x",
                "https://user:pw@example.com/", "https://exa mple.com", "ftp://example.com"):
        r = await create(client, provider="link", rounds="all", link=bad)
        assert r.status_code == 422, bad
        assert r.json()["detail"]["field"] == "video_link" and r.json()["detail"]["message"]
    ok = await create(client, provider="link", rounds="all", link="https://us02web.zoom.us/j/123456789")
    assert ok.status_code == 201


async def test_api_rounds_and_provider_validation_in_plain_words(client, jitsi):
    for bad in (0, -1, 51, "two", True, 1.5):
        r = await create(client, provider="jitsi", rounds=bad)
        assert r.status_code == 422 and r.json()["detail"]["field"] == "video_rounds", bad
    assert (await create(client, provider="zoom", rounds="all")).status_code == 422
    assert (await create(client, provider="none", rounds="all")).status_code == 201
    assert (await create(client, provider="jitsi", rounds="all", link="not a link")).status_code == 422


async def test_host_page_describes_the_video_choice(client, db, jitsi):
    f, _ = await video_meeting(db, {"provider": "jitsi", "rounds": 2, "link": "https://meet.google.com/abc-defg-hij"})
    html = (await client.get(f"/m/{f.slug}/host/{tokens.host_token(f.id)}")).text
    assert 'id="video-card"' in html and "in the first 2 rounds" in html and "meet.google.com" in html
    f2, _ = await video_meeting(db, LINK)
    html2 = (await client.get(f"/m/{f2.slug}/host/{tokens.host_token(f2.id)}")).text
    assert "Everybody opens your call link" in html2


# ---------------------------------------------------------------- the dashboard banner

async def test_guidance_says_whether_there_is_a_call_but_never_hands_out_a_token(client, db, jitsi):
    f, m = await video_meeting(db)
    r = await client.get("/api/v1/guidance", params={"user_id": m["p0"].user_id, "fractal_id": f.id})
    assert r.status_code == 200
    d = r.json()
    assert d["video"] is True
    assert not re.search(r"eyJ|jwt|/me/", r.text)                       # no token, no personal link
    f2, m2 = await video_meeting(db, {"provider": "none", "rounds": "all", "link": None})
    d2 = (await client.get("/api/v1/guidance", params={"user_id": m2["p0"].user_id, "fractal_id": f2.id})).json()
    assert d2["video"] is False
    waiting = guidance.guide(guidance.GuideState(fractal_status="waiting", is_member=True), real_now())
    assert waiting["video"] is False


async def test_the_banner_script_links_only_to_a_saved_personal_page_path():
    import os
    src = open(os.path.join(os.path.dirname(__file__), "..", "static", "guide_banner.js")).read()
    assert "fractal_me_path" in src and "\\/me\\/" in src
    assert "jwt" not in src.lower() and "external_api" not in src
