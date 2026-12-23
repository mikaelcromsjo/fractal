"""Security pass on the meeting surface (Phase 5): headers, abuse limits, injection, hostile input,
the old test/debug routes, the stop-emails link and forgetting a person."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from conftest import RecordingAdapter
from infrastructure.models import Contact, FractalMember, HelpRequest, NotificationLog, Outbox, User
from meeting_helpers import DAY, HOUR, MINUTE, START, make_meeting, outbox, sign_up, sign_up_many
from routers import meetings_router
from services import logredact, meeting_service as meetings, notify as notify_module, tokens
from services.messages import EVENTS, render
from services.ratelimit import SlidingWindowLimiter

pytestmark = pytest.mark.asyncio
API = "/api/v1/meetings"
OLD = "/api/v1/fractals"


def real_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


async def live_meeting(client, db, **extra):
    """A meeting made through the API, one person signed up (verified) with personal path, plus the host path."""
    body = {"name": "Security test", "start_at": (real_now() + 3 * DAY).isoformat(), **extra}
    created = (await client.post(API, json=body, headers={"x-forwarded-for": "9.9.9.1"})).json()
    slug = created["slug"]
    host = "/" + created["host_url"].split("/", 3)[3]
    f = await meetings.get_by_slug(db, slug)
    member = await sign_up(db, f, "ann@example.com", real_now())
    return slug, host, f"/m/{slug}/me/{tokens.member_token(member.id)}", f, member


# ---------------------------------------------------------------- headers on every page

def csp(r):
    return r.headers["content-security-policy"]


def directive(policy, name):
    for part in policy.split(";"):
        part = part.strip()
        if part.startswith(name + " "):
            return part[len(name) + 1:].split()
    return None


async def test_every_page_has_the_security_headers(client, db):
    slug, host, me, f, member = await live_meeting(client, db)
    stop = meetings.stop_path(f, member.user_id)
    pages = {
        "new": "/m/new", "invite": f"/m/{slug}", "me": me, "host": host, "verify-bad": f"/m/{slug}/verify/nope",
        "stop": stop, "error-public": "/m/zzzzzzzz", "error-private": f"/m/{slug}/me/wrongwrongwrongwrong",
        "unknown-m-path": f"/m/{slug}/nothing/here/at/all",
    }
    for name, path in pages.items():
        r = await client.get(path)
        assert r.headers["x-content-type-options"] == "nosniff", name
        assert r.headers["referrer-policy"] == "no-referrer", name
        policy = csp(r)
        # a path no route knows gets FastAPI's JSON 404: the middleware locks it down completely
        assert directive(policy, "default-src") == (["'none'"] if name == "unknown-m-path" else ["'self'"]), (name, policy)
        script = directive(policy, "script-src") or directive(policy, "default-src")
        assert "'unsafe-inline'" not in script and "'unsafe-eval'" not in script, name
        assert directive(policy, "base-uri") == ["'none'"], name
        assert directive(policy, "frame-ancestors"), name
        if name != "unknown-m-path":
            assert directive(policy, "object-src") == ["'none'"] and directive(policy, "form-action") == ["'self'"], name
    # no-store on every page that carries a secret in its address
    for name in ("me", "host", "stop", "error-private", "verify-bad"):
        assert (await client.get(pages[name])).headers["cache-control"] == "no-store", name


async def test_frame_ancestors_only_telegram_where_a_mini_app_needs_it(client, db):
    slug, host, me, f, member = await live_meeting(client, db)
    telegram = ["https://web.telegram.org", "https://*.telegram.org"]
    for path in ("/m/new", me, host):                       # opened by the bot as web_app buttons
        r = await client.get(path)
        assert directive(csp(r), "frame-ancestors") == telegram, path
        assert "x-frame-options" not in r.headers, path   # DENY would stop Telegram Web from showing it
    for path in (f"/m/{slug}", meetings.stop_path(f, member.user_id), "/m/zzzzzzzz"):
        r = await client.get(path)
        assert directive(csp(r), "frame-ancestors") == ["'none'"], path
        assert r.headers["x-frame-options"] == "DENY", path


async def test_personal_page_csp_allows_only_what_it_shows(client, db, jitsi):
    slug, host, me, f, member = await live_meeting(client, db)
    policy = csp(await client.get(me))
    assert directive(policy, "default-src") == ["'self'"]
    assert f"https://{jitsi.domain}" in directive(policy, "frame-src")
    assert "https://www.youtube-nocookie.com" in directive(policy, "frame-src")
    assert f"https://{jitsi.domain}" in directive(policy, "script-src") and "'unsafe-inline'" not in directive(policy, "script-src")
    assert f"wss://{jitsi.domain}" in directive(policy, "connect-src")
    # the other pages never frame anything or load scripts from Jitsi
    other = csp(await client.get(f"/m/{slug}"))
    assert directive(other, "frame-src") == ["'none'"] and directive(other, "script-src") == ["'self'"]


async def test_no_page_uses_inline_script_or_event_handlers(client, db):
    slug, host, me, f, member = await live_meeting(client, db)
    for path in ("/m/new", f"/m/{slug}", me, host, meetings.stop_path(f, member.user_id)):
        html = (await client.get(path)).text
        for tag in re.findall(r"<script\b[^>]*>", html):
            assert "src=" in tag or 'type="application/json"' in tag, (path, tag)
        assert not re.search(r"\son(click|load|error|submit|change)\s*=", html), path
        assert "javascript:" not in html.lower(), path


async def test_api_json_has_headers_and_secret_paths_are_not_cached(client, db):
    slug, host, me, f, member = await live_meeting(client, db)
    api_me = f"{API}/{slug}/me/{tokens.member_token(member.id)}"
    r = await client.get(api_me)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    assert directive(csp(r), "default-src") == ["'none'"]
    r = await client.get(f"{API}/{slug}")
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["referrer-policy"] == "no-referrer"
    r = await client.get(f"{API}/{slug}/me/nope")
    assert r.status_code == 403 and r.headers["cache-control"] == "no-store"
    r = await client.get("/static/meetings.js")
    assert r.headers["x-content-type-options"] == "nosniff"


# ---------------------------------------------------------------- body size

async def test_oversized_bodies_are_refused(client):
    big = b"a" * (70 * 1024)
    r = await client.post(f"{API}/abcdefgh/signup", content=big, headers={"content-type": "application/json"})
    assert r.status_code == 413 and r.json()["detail"]["code"] == "too_large"
    r = await client.post("/m/abcdefgh/signup", content=b"email=" + big, headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 413

    async def chunks():                                    # no Content-Length: streamed
        for _ in range(80):
            yield b"x" * 1024
    r = await client.post(f"{API}/abcdefgh/signup", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413


async def test_normal_bodies_still_pass_the_size_guard(client):
    async def small():
        yield b'{"name": "Ok", "start_at": "2999-01-01T10:00:00+00:00"}'
    r = await client.post(API, content=small(), headers={"content-type": "application/json", "x-forwarded-for": "9.9.9.2"})
    assert r.status_code == 422 or r.status_code == 201      # reached the app (a year-ahead date is refused there)


# ---------------------------------------------------------------- hostile paths

HOSTILE = ["../../etc/passwd", "%2e%2e%2f", "a" * 5000, "'; DROP TABLE users;--", "<script>alert(1)</script>",
           "%00", "..%5c..", "abcdefg\u202e", "\uff41\uff42\uff43\uff44\uff45\uff46\uff47\uff48", "//evil.example", "%2F%2Fevil.example"]


async def test_hostile_slug_and_token_values_give_a_plain_404_page(client, db):
    slug, host, me, f, member = await live_meeting(client, db)
    for bad in HOSTILE:
        meetings_router.bad_link_limiter.reset()
        for path in (f"/m/{bad}", f"/m/{bad}/me/{bad}", f"/m/{bad}/host/{bad}", f"/m/{bad}/verify/{bad}",
                     f"/m/{slug}/me/{bad}", f"/m/{slug}/host/{bad}", f"/m/{slug}/verify/{bad}", f"/m/{slug}/stop/{bad}"):
            r = await client.get(path)
            assert r.status_code in (404, 400, 307), (path[:60], r.status_code)
            if r.status_code == 307:     # Starlette tidying a path like /m/../ : it must stay on this site
                assert r.headers["location"].startswith(("/", "http://test/")) and "evil" not in r.headers["location"]
            assert "<script>alert(1)</script>" not in r.text and "DROP TABLE" not in r.text
        for path in (f"{API}/{bad}", f"{API}/{bad}/me/{bad}", f"{API}/{slug}/host/{bad}"):
            r = await client.get(path)
            assert r.status_code in (403, 404, 422, 307), (path[:60], r.status_code)
            if r.status_code == 307:
                assert r.headers["location"].startswith(("/", "http://test/")) and "evil" not in r.headers["location"]
    # the people and the meeting are untouched
    assert (await db.execute(select(func.count()).select_from(User))).scalar_one() >= 1


async def test_303_after_checkin_goes_only_to_the_same_site_page(client, db):
    slug, host, me, f, member = await live_meeting(client, db, checkin_minutes=1440)
    r = await client.post(me + "/confirm")
    assert r.status_code == 303 and r.headers["location"] == me
    # a slug cannot carry a redirect target: only 8 characters of a fixed alphabet reach the redirect code
    r = await client.post("/m/%2F%2Fevil.example/me/" + tokens.member_token(member.id) + "/confirm")
    assert r.status_code == 404 and "location" not in r.headers


# ---------------------------------------------------------------- email and calendar injection

def test_normalize_email_refuses_tricks():
    n = notify_module.normalize_email
    assert n("Ann.Lee+tag@Example.com") == "ann.lee+tag@example.com"
    assert n("a@b.c\u200bom") == "a@b.com"                  # IDNA drops zero-width characters: the result is plain ASCII
    assert n("\u00e5ke@example.com") is None                       # look-alike / non-ASCII before the @
    assert n("ann@ex\u00e4mple.com") == "ann@xn--exmple-cua.com"   # domains become plain ASCII
    for bad in ["a@b.com\nBcc: x@y.com", "a@b.com\r\nSubject: x", "a\x00@b.com", "a@b.com\x00",
                "a b@c.com", "a@@b.com", "a@b", "a@.com", "a@b..com", "@b.com", ".a@b.com", "a.@b.com", "a..b@c.com",
                '"a"@b.com', "<a@b.com>", "a@b.com,c@d.com", "a@b.com;c@d.com", "a@127.0.0.1", "a@-b.com", "a@b-.com",
                "x" * 70 + "@b.com", "a@" + "b" * 300 + ".com", "a(b)@c.com", "a@b.com ", None, 5]:
        if bad == "a@b.com ":
            assert n(bad) == n("a@b.com\u2028") == "a@b.com"   # surrounding white space is trimmed, not a trick
        else:
            assert n(bad) is None, repr(bad)


async def test_hostile_name_cannot_inject_headers_or_html(db):
    hostile = "Bob\r\nBcc: evil@example.com\r\nX-Evil: 1"
    f = await make_meeting(db, name="Meet\r\nSubject: pwned", description="line1\r\nBcc: x@y.com")
    assert "\r" not in f.name and "\r" not in f.description
    await meetings.signup_email(db, f, "bob@example.com", hostile, now=START - 5 * DAY)
    mail = (await outbox(db))[0]
    assert "\r" not in mail.subject and "\n" not in mail.subject
    msg = notify_module.build_email(render("reminder_1d", {"first_name": hostile, "name": f.name, "stop_url": "https://x/y"}), "bob@example.com")
    assert msg["Bcc"] is None and msg["X-Evil"] is None
    assert str(msg["Subject"]).count("\n") == 0
    with pytest.raises(ValueError):
        notify_module.build_email(render("cancelled", {"name": "x"}), "a@b.com\nBcc: x@y.com")


async def test_ics_survives_hostile_text(db):
    name = "Evil; DESC=1, X\r\nBEGIN:VEVENT\\n\u2028END:VCALENDAR"
    f = await make_meeting(db, name=name, description="Line\r\nURL:https://evil.example\nATTENDEE:x;y,z\\")
    ics = meetings.ics_for(f)
    starts = [line for line in ics.split("\r\n") if line.startswith(("BEGIN:", "END:"))]
    assert starts == ["BEGIN:VCALENDAR", "BEGIN:VEVENT", "END:VEVENT", "END:VCALENDAR"]     # no extra block
    assert "\r\nURL:https://evil" not in ics and "\r\nATTENDEE" not in ics
    assert [line.split(":")[0] for line in ics.split("\r\n") if line and not line.startswith(" ")].count("URL") == 1
    for line in ics.split("\r\n")[:-1]:
        assert "\n" not in line and "\r" not in line
        assert len(line.encode()) <= 75
    assert "\\;" in ics and "\\," in ics


async def test_unicode_tricks_in_names_are_removed(db):
    f = await make_meeting(db)
    r = await meetings.signup_email(db, f, "u@example.com", "Ann\u202eSelim\u200b\u2066x\u2069\x85\u0007 Lee", now=START - 5 * DAY)
    user = await db.get(User, r.user.id)
    assert user.username == "AnnSelimx Lee"                     # bidi overrides, zero-width space, C0/C1 controls gone
    assert meetings._clean_text("e\u0301", 10, "x") == "\u00e9"  # NFC
    assert meetings._clean_text("\U0001F468\u200d\U0001F469", 10, "x") == "\U0001F468\u200d\U0001F469"   # ZWJ emoji kept
    with pytest.raises(meetings.Invalid):
        meetings._clean_text("\u200b\u202e  ", 10, "name", required=True)


# ---------------------------------------------------------------- abuse limits

async def test_client_ip_trusts_only_the_last_forwarded_entry_from_a_private_peer():
    from types import SimpleNamespace as NS

    def req(peer, xff=None):
        return NS(client=NS(host=peer), headers={"x-forwarded-for": xff} if xff else {})

    ip = meetings_router.client_ip
    assert ip(req("172.18.0.1", "6.6.6.6, 203.0.113.5")) == "203.0.113.5"        # nginx appended the real one last
    assert ip(req("172.18.0.1", "1.1.1.1")) == "1.1.1.1"
    assert ip(req("8.8.4.4", "6.6.6.6")) == "8.8.4.4"                  # not our proxy: header ignored
    assert ip(req("172.18.0.1")) == "172.18.0.1"
    assert ip(req("172.18.0.1", "2001:db8:1:2:aaaa:bbbb:cccc:dddd")) == ip(req("172.18.0.1", "2001:db8:1:2::1")) == "2001:db8:1:2::/64"
    assert ip(req("2606:4700::1111", "6.6.6.6")) == "2606:4700::/64"


async def test_wrong_links_are_limited_per_address_but_right_ones_still_work(client, db):
    slug, host, me, f, member = await live_meeting(client, db)
    meetings_router.bad_link_limiter.reset()
    same = {"x-forwarded-for": "7.7.7.7"}
    for i in range(meetings_router.bad_link_limiter.limit):
        assert (await client.get(f"{API}/{slug}/me/wrong{i:020d}", headers=same)).status_code == 403
    assert (await client.get(f"{API}/{slug}/me/wrong-one-more-xxxxxxxx", headers=same)).status_code == 429
    assert (await client.get(f"/m/{slug}/host/wrong-one-more-xxxxxxxx", headers=same)).status_code == 429
    assert (await client.get(me, headers=same)).status_code == 429                  # blocked, even for a real link
    assert (await client.get(me, headers={"x-forwarded-for": "7.7.7.8"})).status_code == 200   # other people are fine
    # people who only use real links never count
    meetings_router.bad_link_limiter.reset()
    for _ in range(100):
        assert (await client.get(f"{API}/{slug}/me/{tokens.member_token(member.id)}", headers=same)).status_code == 200


async def test_video_call_token_has_a_per_address_limit_too(client, db, monkeypatch, jitsi):
    slug, host, me, f, member = await live_meeting(client, db)
    monkeypatch.setattr(meetings_router, "video_ip_limiter", SlidingWindowLimiter(3, 600))
    path = f"{API}/{slug}/me/{tokens.member_token(member.id)}/video"
    codes = [(await client.post(path, headers={"x-forwarded-for": "8.8.8.8"})).status_code for _ in range(5)]
    assert codes[3:] == [429, 429] and 429 not in codes[:3]       # the first three reach the video code (409/403 here)
    assert (await client.post(path, headers={"x-forwarded-for": "8.8.4.4"})).status_code != 429


async def test_stuck_has_a_per_address_limit(client, db, monkeypatch):
    slug, host, me, f, member = await live_meeting(client, db)
    monkeypatch.setattr(meetings_router, "stuck_ip_limiter", SlidingWindowLimiter(2, 600))
    path = f"{API}/{slug}/me/{tokens.member_token(member.id)}/stuck"
    codes = [(await client.post(path, headers={"x-forwarded-for": "8.8.8.8"})).status_code for _ in range(3)]
    assert codes[2] == 429 and 429 not in codes[:2]


async def test_create_and_signup_limits_still_apply(client, monkeypatch):
    monkeypatch.setattr(meetings_router, "create_limiter", SlidingWindowLimiter(2, 3600))
    start = (real_now() + 3 * DAY).isoformat()
    codes = [(await client.post(API, json={"name": "x", "start_at": start}, headers={"x-forwarded-for": "4.4.4.4"})).status_code
             for _ in range(3)]
    assert codes == [201, 201, 429]


# ---------------------------------------------------------------- mass sign-up and mail bombing

async def test_signup_stops_at_the_participant_cap(db):
    f = await make_meeting(db, max_participants=3, min_participants=2)
    for i in range(3):
        await meetings.signup_email(db, f, f"p{i}@example.com", None, now=START - 5 * DAY)
    with pytest.raises(meetings.MeetingFull) as full:
        await meetings.signup_email(db, f, "p9@example.com", None, now=START - 5 * DAY)
    assert "full" in str(full.value) and full.value.code == "meeting_full"
    again = await meetings.signup_email(db, f, "p1@example.com", None, now=START - 5 * DAY + 2 * HOUR)   # already in: fine
    assert not again.created
    assert (await db.execute(select(func.count()).select_from(FractalMember).where(FractalMember.fractal_id == f.id))).scalar_one() == 3


async def test_the_default_cap_is_500_and_visible_in_the_config(db):
    f = await make_meeting(db)
    assert meetings.meeting_config(f)["max_participants"] == 500
    with pytest.raises(meetings.Invalid):
        await make_meeting(db, max_participants=1)
    with pytest.raises(meetings.Invalid):
        await make_meeting(db, max_participants=100000)
    with pytest.raises(meetings.Invalid):
        await make_meeting(db, min_participants=10, max_participants=5)


async def test_full_meeting_message_through_api_and_form(client, db):
    body = {"name": "Small", "start_at": (real_now() + 3 * DAY).isoformat(), "max_participants": 2, "min_participants": 1}
    slug = (await client.post(API, json=body, headers={"x-forwarded-for": "9.9.9.3"})).json()["slug"]
    for i in range(2):
        assert (await client.post(f"{API}/{slug}/signup", json={"email": f"p{i}@example.com"}, headers={"x-forwarded-for": "9.9.9.4"})).status_code == 200
    r = await client.post(f"{API}/{slug}/signup", json={"email": "late@example.com"}, headers={"x-forwarded-for": "9.9.9.4"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "meeting_full"
    r = await client.post(f"/m/{slug}/signup", content=b"email=late%40example.com", headers={"content-type": "application/x-www-form-urlencoded", "x-forwarded-for": "9.9.9.4"})
    assert r.status_code == 409 and "full" in r.text.lower()


async def test_one_confirmation_mail_per_unverified_address_per_hour(db):
    f = await make_meeting(db)
    t = START - 10 * DAY
    for k in range(5):                                       # a script hammering the same victim address
        await meetings.signup_email(db, f, "victim@example.com", "Mallory", now=t + k * MINUTE)
    assert len([m for m in await outbox(db) if m.to_address == "victim@example.com"]) == 1
    await meetings.signup_email(db, f, "victim@example.com", "Mallory", now=t + 61 * MINUTE)   # an hour later: allowed again
    assert len(await outbox(db)) == 2
    # the same address across other meetings counts too
    g = await make_meeting(db, name="Other meeting")
    await meetings.signup_email(db, g, "victim@example.com", None, now=t + 62 * MINUTE)
    assert len(await outbox(db)) == 2


async def test_a_verified_address_may_sign_up_for_two_meetings_in_one_hour(db):
    f, g = await make_meeting(db), await make_meeting(db, name="Second")
    t = START - 10 * DAY
    await sign_up(db, f, "ok@example.com", t)                # verified through sign_up()
    await meetings.signup_email(db, g, "ok@example.com", None, now=t + MINUTE)
    assert len(await outbox(db)) == 2


async def test_host_mail_to_a_third_party_is_limited_too(db):
    start = real_now() + 5 * DAY
    for i in range(3):
        await meetings.create_meeting(db, name=f"Spam {i}", start_at=start, host_email="victim@example.com")
    assert len([m for m in await outbox(db) if m.to_address == "victim@example.com"]) == 1


async def test_add_email_on_the_personal_page_is_limited_too(db):
    f = await make_meeting(db)
    r = await meetings.signup_telegram(db, f, "700001", "Tele", now=START - 5 * DAY)
    for k in range(3):
        await meetings.add_email(db, f, r.member, "someone@example.com", now=START - 4 * DAY + k * MINUTE)
    assert len([m for m in await outbox(db) if m.to_address == "someone@example.com"]) == 1


# ---------------------------------------------------------------- old test/debug routes

OLD_ROUTES = [
    ("post", "/test/vote_all_comments?fractal_id={f}&score=1"), ("post", "/test/generate_representative_votes?fractal_id={f}"),
    ("post", "/test/generate_proposals?fractal_id={f}"), ("post", "/test/vote_all_proposals?fractal_id={f}&score=3"),
    ("post", "/test/generate_comments?fractal_id={f}"), ("post", "/test/full_simulation?fractal_id={f}"),
    ("get", "/test/status/{f}"), ("post", "/debug/comment-votes?group_id={g}"),
]


async def test_test_and_debug_routes_refuse_new_flow_meetings(client, db):
    f = await make_meeting(db, group_size=3, min_participants=2)
    members = await sign_up_many(db, f, 6, START - 10 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    from infrastructure.models import Group, Proposal
    group = (await db.execute(select(Group).where(Group.fractal_id == f.id).limit(1))).scalars().first()
    proposals_before = (await db.execute(select(func.count()).select_from(Proposal))).scalar_one()
    for method, url in OLD_ROUTES:
        r = await getattr(client, method)(OLD + url.format(f=f.id, g=group.id))
        assert r.status_code == 409, (url, r.status_code, r.text[:200])
        assert r.json()["detail"]["code"] == "managed_by_meeting", url
    assert (await db.execute(select(func.count()).select_from(Proposal))).scalar_one() == proposals_before


async def test_test_routes_still_work_for_old_style_fractals(client, db):
    from repositories.fractal_repos import create_fractal_repo
    old = await create_fractal_repo(db, "Old style", "", real_now() + DAY, "waiting", None)
    r = await client.get(f"{OLD}/test/status/{old.id}")
    assert r.status_code == 200 and r.json() == {"status": "no_active_round"}
    from routers import fractal_routers
    assert await fractal_routers._refuse_meeting_group(db, 999999) is None          # unknown Circle: not refused (the route itself was already broken before: it uses a name it never imported)
    r = await client.post(f"{OLD}/test/create_fractal")
    assert r.status_code == 200 and r.json()["ok"] is True


# ---------------------------------------------------------------- logs

def test_log_redaction_covers_every_secret_path():
    token = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6"
    verify = "17." + token
    stop = "23." + token
    for path in (f"/m/abcd2345/me/{token}", f"/m/abcd2345/me/{token}/confirm", f"/m/abcd2345/me/{token}/decline",
                 f"/m/abcd2345/host/{token}", f"/api/v1/meetings/abcd2345/me/{token}/video",
                 f"/api/v1/meetings/abcd2345/me/{token}/stuck", f"/api/v1/meetings/abcd2345/me/{token}/email",
                 f"/api/v1/meetings/abcd2345/host/{token}/postpone", f"/m/abcd2345/verify/{verify}",
                 f"/api/v1/meetings/verify/{verify}?slug=abcd2345", f"/m/abcd2345/stop/{stop}", f"/m/abcd2345/stop/{stop}/resume"):
        cleaned = logredact.redact(f'127.0.0.1 - "GET {path} HTTP/1.1" 200')
        assert token not in cleaned and "<token>" in cleaned, path
    assert "abcd2345" in logredact.redact(f"/m/abcd2345/me/{token}")      # the public slug is left for debugging


async def test_requests_do_not_put_tokens_or_emails_in_the_log(client, db, caplog):
    import logging
    slug, host, me, f, member = await live_meeting(client, db)
    caplog.set_level(logging.DEBUG)
    await client.get(me)
    await client.post(f"{API}/{slug}/signup", json={"email": "secretperson@example.com"}, headers={"x-forwarded-for": "3.3.3.3"})
    await client.get(host)
    text = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("httpx"))   # (httpx is the test client itself)
    assert tokens.member_token(member.id) not in text and "secretperson@example.com" not in text
    assert host.rsplit("/", 1)[1] not in text


# ---------------------------------------------------------------- stop emails / unsubscribe

async def test_every_email_has_a_stop_link_and_the_unsubscribe_header(db):
    """Every event that can reach a person's inbox carries the personal "stop emails" link."""
    f = await make_meeting(db, group_size=3, min_participants=2, host_email="host@example.com")
    members = await sign_up_many(db, f, 6, START - 10 * DAY)
    await meetings.signup_email(db, f, "fresh@example.com", "Fresh", now=START - 9 * DAY)       # signup_confirm
    await meetings.add_email(db, f, (await meetings.signup_telegram(db, f, "700123", "T", now=START - 9 * DAY)).member,
                             "telegramperson@example.com", now=START - 9 * DAY)                    # email_added
    for now in (START - 15 * DAY, START - 4 * DAY, START - 25 * HOUR, START - 59 * MINUTE):
        await meetings.run_schedule(db, now)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.broadcast(db, f, "Hello everyone")
    await meetings.run_schedule(db, START + MINUTE)
    mails = await outbox(db)
    assert len(mails) >= 15
    kinds = set()
    for mail in mails:
        assert re.search(r"Stop emails for this meeting: https://fractal\.example/m/\w{8}/stop/\d+\.[\w-]{32}\n", mail.body_text), mail.subject
        assert "/stop/" in mail.body_html and "Stop emails for this meeting" in mail.body_html
        kinds.add(mail.subject.split(":")[0])
    # and the same for the events that need other set-up (host mails, postponed, rescheduled, cancelled, stuck)
    for event in EVENTS:
        message = render(event, {"name": "N", "first_name": "A", "stop_url": "https://fractal.example/m/abcd2345/stop/1.x"})
        assert "Stop emails" in message.email_text() and "Stop emails" not in message.text      # Telegram text has no footer


async def test_stop_footer_on_postponed_cancelled_and_host_mails(db):
    f = await make_meeting(db, host_email="host@example.com", min_participants=4)
    members = await sign_up_many(db, f, 2, START - 10 * DAY)
    await meetings.check_in(db, f, members[0], "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)                       # too few -> postponed (+ postponed_host)
    await meetings.postpone(db, f, START + 7 * DAY, now=START + 2 * MINUTE)      # rescheduled
    await meetings.cancel(db, f)                                           # cancelled
    subjects = [m.subject for m in await outbox(db)]
    for needle in ("Postponed", "Action needed", "New time", "Cancelled", "Your meeting is ready"):
        assert any(s.startswith(needle) for s in subjects), (needle, subjects)
    for mail in await outbox(db):
        assert "/stop/" in mail.body_text, mail.subject


async def test_smtp_mail_has_list_unsubscribe_headers():
    url = "https://fractal.example/m/abcd2345/stop/5.abc"
    msg = notify_module.build_email(render("reminder_1d", {"name": "N", "first_name": "A", "stop_url": url}), "a@example.com")
    assert msg["List-Unsubscribe"] == f"<{url}>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert url in msg.get_body(("plain",)).get_content() and url in msg.get_body(("html",)).get_content()


async def test_stop_link_get_asks_post_stops_and_notifier_respects_it(client, db):
    f = await make_meeting(db, start=real_now() + 3 * DAY, now=real_now())
    m = await sign_up(db, f, "stopper@example.com", real_now())
    path = meetings.stop_path(f, m.user_id)
    r = await client.get(path)                                             # a mail scanner opening the link changes nothing
    assert r.status_code == 200 and "Stop emails for this meeting?" in r.text
    assert not await meetings.emails_stopped(db, f.id, m.user_id)
    r = await client.post(path, headers={"content-type": "application/x-www-form-urlencoded"}, content=b"List-Unsubscribe=One-Click")
    assert r.status_code == 200 and "No more emails" in r.text
    assert await meetings.emails_stopped(db, f.id, m.user_id)
    await client.post(path)                                                # twice is fine
    before = len(await outbox(db))
    await meetings.broadcast(db, f, "hello")
    await meetings.run_schedule(db, f.start_date - 30 * MINUTE)            # check-in message
    assert len(await outbox(db)) == before                                  # nothing more by email
    # the person is still a member and can still check in
    assert (await client.get(f"/m/{f.slug}/me/{tokens.member_token(m.id)}")).status_code == 200
    # turn them back on
    r = await client.post(path + "/resume")
    assert r.status_code == 200 and "Emails are back on" in r.text
    await meetings.broadcast(db, f, "hello again")
    assert len(await outbox(db)) == before + 1


async def test_stop_is_per_meeting_and_per_person(db):
    f, g = await make_meeting(db), await make_meeting(db, name="Other")
    a, b = await sign_up(db, f, "a@example.com", START - 5 * DAY), await sign_up(db, f, "b@example.com", START - 5 * DAY)
    ga = await sign_up(db, g, "a@example.com", START - 5 * DAY + HOUR * 2)
    await meetings.stop_emails(db, f, a.user_id)
    mails_before = len(await outbox(db))
    await meetings.broadcast(db, f, "to f")
    await meetings.broadcast(db, g, "to g")
    sent = [m for m in (await outbox(db))[mails_before:]]
    assert sorted(m.to_address for m in sent if "to f" in m.body_text) == ["b@example.com"]
    assert [m.to_address for m in sent if "to g" in m.body_text] == ["a@example.com"]


async def test_signing_up_again_turns_emails_back_on(db):
    f = await make_meeting(db)
    m = await sign_up(db, f, "back@example.com", START - 10 * DAY)
    await meetings.stop_emails(db, f, m.user_id)
    await meetings.signup_email(db, f, "back@example.com", None, now=START - 9 * DAY)
    assert not await meetings.emails_stopped(db, f.id, m.user_id)


async def test_stop_link_checks_its_token(client, db):
    f = await make_meeting(db)
    a = await sign_up(db, f, "a@example.com", START - 5 * DAY)
    b = await sign_up(db, f, "b@example.com", START - 5 * DAY)
    good = meetings.stop_path(f, a.user_id)
    forged = f"/m/{f.slug}/stop/{b.user_id}." + good.rsplit(".", 1)[1]              # a's signature on b's id
    other = meetings.stop_path(await make_meeting(db, name="Other"), a.user_id)      # token of another meeting
    for bad in (forged, other.replace(other.split("/")[2], f.slug), good[:-1] + "x", f"/m/{f.slug}/stop/nope", f"/m/{f.slug}/stop/9999.zzz"):
        r = await client.post(bad)
        assert r.status_code == 404, bad
    assert not await meetings.emails_stopped(db, f.id, a.user_id) and not await meetings.emails_stopped(db, f.id, b.user_id)


# ---------------------------------------------------------------- forgetting a person

async def test_forget_email_removes_contacts_outbox_log_and_anonymises(db):
    f = await make_meeting(db, host_email="host@example.com")
    gone = await sign_up(db, f, "gone@example.com", START - 10 * DAY, name="Greta Garbo")
    keep = await sign_up(db, f, "keep@example.com", START - 10 * DAY, name="Keep Me")
    await meetings.run_schedule(db, START - 4 * DAY)
    await meetings.stop_emails(db, f, gone.user_id)
    db.add(HelpRequest(fractal_id=f.id, user_id=gone.user_id, circle_number=1, round_level=0))
    await db.commit()
    counts = await meetings.forget_email(db, "Gone@Example.com")
    assert counts["users"] == 1 and counts["contacts"] == 1 and counts["outbox"] >= 1 and counts["notification_log"] >= 1
    assert counts["help_requests"] == 1 and counts["memberships"] == 1
    assert (await db.execute(select(Contact).where(Contact.address == "gone@example.com"))).first() is None
    assert (await db.execute(select(Outbox).where(Outbox.to_address == "gone@example.com"))).first() is None
    assert (await db.execute(select(NotificationLog).where(NotificationLog.user_id == gone.user_id))).first() is None
    user = await db.get(User, gone.user_id)
    assert user.username == "Deleted person" and user.telegram_id == f"deleted-{user.id}" and not user.prefs
    assert "gone@example.com" not in repr([m.body_text for m in await outbox(db)])
    # other people are untouched
    assert (await db.get(User, keep.user_id)).username == "Keep Me"
    assert (await db.execute(select(Contact).where(Contact.address == "keep@example.com"))).first() is not None
    # nothing left to do the second time, and the address can sign up again as a new person
    again = await meetings.forget_email(db, "gone@example.com")
    assert again == {"users": 0, "contacts": 0, "outbox": 0, "notification_log": 0, "help_requests": 0, "memberships": 0}
    fresh = await meetings.signup_email(db, f, "gone@example.com", "New Greta", now=START - 9 * DAY)
    assert fresh.user.id != gone.user_id
    with pytest.raises(meetings.Invalid):
        await meetings.forget_email(db, "not an email")


def test_forget_email_script_exists_and_has_a_dry_run():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "scripts", "forget_email.py")
    if not os.path.exists(path):                               # the dev container mounts ./scripts at /app/scripts
        path = "/app/scripts/forget_email.py"
    spec = importlib.util.spec_from_file_location("forget_email", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.main) and callable(module.parse_args)
    assert module.parse_args(["a@b.com", "--yes"]).yes is True and module.parse_args(["a@b.com"]).yes is False


async def test_guidance_stuck_has_the_per_address_limit_too(client, db, monkeypatch):
    """The dashboard's "I'm stuck" trusts a number from the browser, so one address may only ask so often."""
    monkeypatch.setattr(meetings_router, "stuck_ip_limiter", SlidingWindowLimiter(2, 600))
    codes = [(await client.post("/api/v1/guidance/stuck", json={"user_id": 999999 + i}, headers={"x-forwarded-for": "5.6.7.8"})).status_code
             for i in range(3)]
    assert codes == [404, 404, 429]         # unknown people, but the third try never gets that far


async def test_two_pollers_at_once_run_one_tick(db_factory, monkeypatch):
    """Found by scripts/simulate_full.py: two pollers in the same second both started the meeting and made two rounds."""
    import asyncio
    from services import fractal_service
    ran, gate = [], asyncio.Event()

    async def slow_tick(db, now=None):
        ran.append(1)
        await gate.wait()

    monkeypatch.setattr(fractal_service, "_check_fractals", slow_tick)

    async def one():
        async with db_factory() as s:
            await fractal_service.check_fractals(s, None)

    first = asyncio.create_task(one())
    await asyncio.sleep(0.5)
    await one()                       # arrives while the first is busy: skips
    assert ran == [1]
    gate.set()
    await first
    await one()                       # the lock is free again
    assert ran == [1, 1]
