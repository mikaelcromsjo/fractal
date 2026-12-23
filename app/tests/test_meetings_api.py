"""The /api/v1/meetings HTTP API, driven through the real FastAPI app."""
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from conftest import RecordingAdapter
from infrastructure.models import Contact, FractalMember, Outbox
from routers import meetings_router
from services.ratelimit import SlidingWindowLimiter

pytestmark = pytest.mark.asyncio
BASE = "/api/v1/meetings"


def soon(**delta):
    return (datetime.now(timezone.utc) + timedelta(**delta)).replace(microsecond=0).isoformat()


async def create(client, **extra):
    body = {"name": "Town hall", "description": "About the park", "start_at": soon(days=3), **extra}
    r = await client.post(BASE, json=body)
    assert r.status_code == 201, r.text
    return r.json()


def parts(created):
    slug = created["slug"]
    host_token = created["host_url"].rsplit("/", 1)[1]
    return slug, host_token


async def signup(client, slug, email, name="Ann Lee", ip="1.2.3.4"):
    return await client.post(f"{BASE}/{slug}/signup", json={"email": email, "name": name},
                             headers={"x-forwarded-for": ip})


async def personal(db_factory, email):
    """The personal path of a signed-up address, read from the mail it was sent in."""
    async with db_factory() as db:
        mails = (await db.execute(select(Outbox).where(Outbox.to_address == email).order_by(Outbox.id))).scalars().all()
    link = re.search(r"https://fractal\.example(/m/\w+/me/[\w-]+)", mails[0].body_text)
    return link.group(1)


async def test_create_returns_slug_and_links(client):
    c = await create(client)
    assert re.fullmatch(r"[a-z2-9]{8}", c["slug"])
    assert c["invite_url"] == f"https://fractal.example/m/{c['slug']}"
    assert re.fullmatch(rf"https://fractal\.example/m/{c['slug']}/host/[\w-]{{22,}}", c["host_url"])
    assert c["ics_url"].endswith(f"/{c['slug']}/event.ics") and c["status"] == "waiting"


async def test_create_validation(client):
    bad = [
        {"start_at": "2027-05-01T18:00:00"},                    # no timezone
        {"start_at": soon(minutes=1)},                          # too soon
        {"start_at": soon(days=400)},
        {"name": "   "}, {"name": "x" * 400},
        {"round_time": 0}, {"round_time": 99999}, {"group_size": 1}, {"min_participants": 0},
        {"checkin_minutes": 1}, {"reminders": [5]}, {"host_email": "not an email"},
        {"video": {"provider": "zoom"}}, {"video": {"rounds": 0}}, {"video": {"link": "javascript:alert(1)"}},
        {"opening": {"url": "ftp://x"}}, {"opening": {"minutes": -1}},
    ]
    for extra in bad:
        body = {"name": "Ok", "start_at": soon(days=3), **extra}
        meetings_router.create_limiter.reset()
        r = await client.post(BASE, json=body)
        assert r.status_code in (422, 400), (extra, r.status_code)


async def test_long_round_times_are_allowed(client):
    for minutes in (30, 1440, 4320, 43200):
        r = await client.post(BASE, json={"name": "Slow", "start_at": soon(days=3), "round_time": minutes})
        assert r.status_code == 201
    info = (await client.get(f"{BASE}/{r.json()['slug']}")).json()
    assert info["round_time_minutes"] == 43200


async def test_public_info_has_no_secrets(client, db_factory):
    c = await create(client, host_email="host@example.com")
    slug, host_token = parts(c)
    await signup(client, slug, "ann@example.com")
    text = (await client.get(f"{BASE}/{slug}")).text
    info = (await client.get(f"{BASE}/{slug}")).json()
    assert info["name"] == "Town hall" and info["signed_up_count"] == 1 and info["signup_open"] is True
    assert info["telegram_url"].endswith(f"?start=fractal_{slug}")
    assert info["video"] == {"enabled": False} and info["opening"] == {"enabled": False}
    for secret in (host_token, "ann@example.com", "host@example.com", "Ann", "token"):
        assert secret not in text


async def test_unknown_or_junk_slugs_are_404(client):
    for slug in ("zzzzzzzz", "ABCDEFGH", "short", "a" * 40, "..%2f..", "abcd 123"):
        assert (await client.get(f"{BASE}/{slug}")).status_code == 404
        assert (await client.get(f"{BASE}/{slug}/event.ics")).status_code == 404
        assert (await client.post(f"{BASE}/{slug}/signup", json={"email": "a@b.co"})).status_code == 404


async def test_signup_flow_with_verification(client, db_factory):
    slug, _ = parts(await create(client))
    r = await signup(client, slug, "Ann@Example.com")
    assert r.status_code == 200 and r.json() == {"ok": True, "channel": "email", "next": "check_email"}
    assert "token" not in r.text and "/me/" not in r.text            # the answer carries no link
    async with db_factory() as db:
        mail = (await db.execute(select(Outbox))).scalars().one()
        assert mail.to_address == "ann@example.com"
        contact = (await db.execute(select(Contact))).scalars().one()
        assert contact.verified_at is None
    # the mail links to the web page (/m/<slug>/verify/<token>); the JSON endpoint takes the same token
    web = re.search(r"/m/(\w+)/verify/([\w.-]+)", mail.body_text)
    assert web and "/api/" not in mail.body_text.split("/verify/")[0].rsplit("http", 1)[1]
    verify_path = f"/api/v1/meetings/verify/{web.group(2)}?slug={web.group(1)}"
    ok = await client.get(verify_path)
    assert ok.status_code == 200 and ok.json()["verified"] is True and ok.json()["me_path"].startswith(f"/m/{slug}/me/")
    assert (await client.get(verify_path)).status_code == 200                 # opening it twice is fine
    async with db_factory() as db:
        assert (await db.execute(select(Contact))).scalars().one().verified_at is not None


async def test_verify_rejects_tampered_links(client):
    slug, _ = parts(await create(client))
    await signup(client, slug, "ann@example.com")
    for token in ("1.AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", "x", "999.abc", "1", "1.", ".x"):
        assert (await client.get(f"{BASE}/verify/{token}")).status_code == 403


async def test_signup_twice_is_one_member_and_looks_the_same(client, db_factory):
    slug, _ = parts(await create(client))
    first = await signup(client, slug, "ann@example.com")
    second = await signup(client, slug, "ann@example.com")
    assert first.json() == second.json()
    async with db_factory() as db:
        assert len((await db.execute(select(FractalMember))).scalars().all()) == 1
        # Phase 5: one confirmation mail per unverified address per hour, so the repeat sends nothing new (the answer is the same)
        assert len((await db.execute(select(Outbox))).scalars().all()) == 1


async def test_signup_validation_and_telegram_channel(client):
    slug, _ = parts(await create(client))
    for email in ("", "nope", "a@b", "a@example.com\r\nBcc: x@y.zz"):
        r = await signup(client, slug, email)
        assert r.status_code == 422 and r.json()["detail"]["field"] == "email"
    t = await client.post(f"{BASE}/{slug}/signup", json={"channel": "telegram"})
    assert t.status_code == 200 and t.json()["telegram_url"].endswith(f"start=fractal_{slug}")
    assert (await client.post(f"{BASE}/{slug}/signup", json={"channel": "fax"})).status_code == 422


async def test_signup_is_rate_limited_per_ip(client, monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(meetings_router, "signup_limiter", SlidingWindowLimiter(3, 60, clock=lambda: clock["t"]))
    slug, _ = parts(await create(client))
    codes = [(await signup(client, slug, f"p{i}@example.com", ip="9.9.9.9")).status_code for i in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert (await signup(client, slug, "other@example.com", ip="8.8.8.8")).status_code == 200   # another address is fine
    clock["t"] = 61
    assert (await signup(client, slug, "later@example.com", ip="9.9.9.9")).status_code == 200


def test_rate_limiter_is_a_sliding_window():
    clock = {"t": 0.0}
    limiter = SlidingWindowLimiter(2, 10, clock=lambda: clock["t"])
    assert limiter.allow("k")
    clock["t"] = 5
    assert limiter.allow("k")
    clock["t"] = 6
    assert not limiter.allow("k")                      # a refused try is not counted
    clock["t"] = 9.9
    assert not limiter.allow("k")
    clock["t"] = 10.1                                  # the first hit slid out
    assert limiter.allow("k") and not limiter.allow("k")
    assert limiter.allow("other")


async def test_personal_page_tokens(client, db_factory):
    c = await create(client)
    slug, host_token = parts(c)
    await signup(client, slug, "ann@example.com")
    path = await personal(db_factory, "ann@example.com")
    token = path.rsplit("/", 1)[1]
    page = await client.get(f"{BASE}/{slug}/me/{token}")
    assert page.status_code == 200
    body = page.json()
    assert body["person"]["name"] == "Ann Lee" and body["person"]["status"] == "signed_up"
    assert body["checkin"]["open"] is False and body["circle"] is None
    for bad in (token[:-1] + ("A" if token[-1] != "A" else "B"), token[:-1], "x", host_token):
        assert (await client.get(f"{BASE}/{slug}/me/{bad}")).status_code == 403
    other = parts(await create(client))[0]
    assert (await client.get(f"{BASE}/{other}/me/{token}")).status_code == 403     # a link works for its own meeting only


async def test_checkin_over_http_respects_the_window(client, db_factory):
    c = await create(client)
    slug, _ = parts(c)
    await signup(client, slug, "ann@example.com")
    token = (await personal(db_factory, "ann@example.com")).rsplit("/", 1)[1]
    early = await client.post(f"{BASE}/{slug}/me/{token}/confirm")
    assert early.status_code == 409 and early.json()["detail"]["code"] == "checkin_not_open"
    # move the start so that check-in is open now
    async with db_factory() as db:
        from infrastructure.models import Fractal
        f = (await db.execute(select(Fractal))).scalars().one()
        f.start_date = datetime.now(timezone.utc) + timedelta(minutes=30)
        await db.commit()
    ok = await client.post(f"{BASE}/{slug}/me/{token}/confirm")
    assert ok.status_code == 200 and ok.json()["person"]["status"] == "confirmed"
    gone = await client.post(f"{BASE}/{slug}/me/{token}/decline")
    assert gone.status_code == 200 and gone.json()["person"]["status"] == "declined"
    async with db_factory() as db:
        f = (await db.execute(select(Fractal))).scalars().one()
        f.start_date = datetime.now(timezone.utc) - timedelta(minutes=10)
        await db.commit()
    late = await client.post(f"{BASE}/{slug}/me/{token}/confirm")
    assert late.status_code == 409 and late.json()["detail"]["code"] == "checkin_closed"


async def test_host_page_needs_the_host_token(client, db_factory):
    c = await create(client)
    slug, host_token = parts(c)
    await signup(client, slug, "ann@example.com")
    ok = await client.get(f"{BASE}/{slug}/host/{host_token}")
    assert ok.status_code == 200
    body = ok.json()
    assert body["counts"]["signed_up"] == 1 and body["counts"]["total"] == 1
    assert body["members"][0]["email"] == "ann@example.com" and body["members"][0]["email_verified"] is False
    assert {i["event"] for i in body["schedule"]} >= {"checkin_open", "started"}
    member_token = (await personal(db_factory, "ann@example.com")).rsplit("/", 1)[1]
    for bad in (member_token, host_token[:-1], "nope"):
        assert (await client.get(f"{BASE}/{slug}/host/{bad}")).status_code == 403
        for action in ("start", "cancel"):
            assert (await client.post(f"{BASE}/{slug}/host/{bad}/{action}")).status_code == 403
        assert (await client.post(f"{BASE}/{slug}/host/{bad}/postpone", json={"start_at": soon(days=9)})).status_code == 403
        assert (await client.post(f"{BASE}/{slug}/host/{bad}/message", json={"text": "hi"})).status_code == 403


async def test_host_actions_over_http(client, db_factory):
    c = await create(client)
    slug, token = parts(c)
    await signup(client, slug, "ann@example.com")
    base = f"{BASE}/{slug}/host/{token}"
    assert (await client.post(f"{base}/start")).status_code == 409           # nobody has checked in
    msg = await client.post(f"{base}/message", json={"text": "Bring a pen"})
    assert msg.status_code == 200 and msg.json() == {"recipients": 1}
    assert (await client.post(f"{base}/message", json={"text": "  "})).status_code == 422
    new_time = soon(days=10)
    moved = await client.post(f"{base}/postpone", json={"start_at": new_time})
    assert moved.status_code == 200 and moved.json()["start_at"] == datetime.fromisoformat(new_time).isoformat()
    assert (await client.post(f"{base}/postpone", json={"start_at": soon(minutes=1)})).status_code == 422
    assert (await client.post(f"{base}/postpone", json={"start_at": "2027-05-01T10:00:00"})).status_code == 422
    cancelled = await client.post(f"{base}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert (await client.post(f"{base}/cancel")).status_code == 409
    assert (await client.post(f"{BASE}/{slug}/signup", json={"email": "late@example.com"})).status_code == 409
    assert (await client.get(f"{BASE}/{slug}")).json()["signup_open"] is False


async def test_ics_endpoint(client):
    slug, _ = parts(await create(client, name="Town; hall"))
    r = await client.get(f"{BASE}/{slug}/event.ics")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/calendar")
    assert "BEGIN:VCALENDAR" in r.text and "SUMMARY:Town\; hall" in r.text
    assert "host" not in r.text.lower().replace("fractal.example", "")


async def test_create_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(meetings_router, "create_limiter", SlidingWindowLimiter(2, 3600))
    codes = []
    for _ in range(3):
        r = await client.post(BASE, json={"name": "x", "start_at": soon(days=3)})
        codes.append(r.status_code)
    assert codes == [201, 201, 429]


async def test_missing_app_secret_is_a_clear_503_not_a_crash(client, monkeypatch):
    from config.settings import settings
    c = await create(client)
    monkeypatch.setattr(settings, "APP_SECRET", "")
    monkeypatch.setattr(settings, "ENV", "production")
    r = await client.get(f"{BASE}/{c['slug']}/host/anything")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "not_configured"


async def test_old_fractals_api_is_still_mounted(client):
    paths = set((await client.get("/openapi.json")).json()["paths"])
    assert "/api/v1/fractals/create_fractal" in paths and "/health" in paths
    assert "/api/v1/meetings/{slug}/signup" in paths
    assert (await client.get("/health")).json()["status"] == "ok"
