"""The old unauthenticated endpoints must not let a stranger change a new-flow meeting.

New-flow meetings (meta["meeting"]) are joined through the invite page (sign-up + check-in), started by the
host page / poller, closed and promoted by the poller. Old-style fractals keep their old behaviour.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatType
from sqlalchemy import select

from infrastructure.models import Fractal, FractalMember, Group, GroupMember, Round, User
from meeting_helpers import DAY, MINUTE, START, make_meeting, sign_up_many
from services import fractal_service, meeting_service as meetings
from services.fractal_service import MeetingManagedError
from telegram.handlers import fractal_telegram as handlers

pytestmark = pytest.mark.asyncio
API = "/api/v1/fractals"
STRANGER = {"web_id": "web-stranger-0001", "display_name": "Mallory"}


def real_now():
    return datetime.now(timezone.utc).replace(microsecond=0)


async def new_meeting(client, name="Bypass test"):
    """Created through the public API, exactly like the orchestrator's manual repro."""
    start = (real_now() + 3 * DAY).isoformat()
    r = await client.post("/api/v1/meetings", json={"name": name, "start_at": start}, headers={"x-forwarded-for": "5.5.5.5"})
    assert r.status_code == 201, r.text
    return r.json()["slug"]


async def row(db, slug):
    return (await db.execute(select(Fractal).where(Fractal.slug == slug))).scalars().one()


async def member_count(db, fractal_id):
    return len((await db.execute(select(FractalMember).where(FractalMember.fractal_id == fractal_id))).scalars().all())


async def old_fractal(db, status="waiting"):
    """An old-style fractal (no meta["meeting"]), made with the old repository function."""
    from repositories.fractal_repos import create_fractal_repo
    return await create_fractal_repo(db, "Old style", "", real_now() + DAY, status, None)


# ---------------------------------------------------------------- joining

async def test_web_auth_does_not_join_a_stranger_to_a_meeting(client, db):
    slug = await new_meeting(client)
    f = await row(db, slug)
    r = await client.post(f"{API}/web_auth?fractal_id={f.id}", json=STRANGER)
    assert r.status_code == 409
    body = r.json()
    assert body["code"] == "use_invite_page" and body["invite_path"] == f"/m/{slug}" and f"/m/{slug}" in body["detail"]
    assert "sign up" in body["detail"].lower()
    assert body["status"] == "error"                      # the dashboard shows its picker + message, not a crash
    assert await member_count(db, f.id) == 0              # the manual repro: no member, no check-in skipped
    user = (await db.execute(select(User).where(User.telegram_id == STRANGER["web_id"]))).scalars().first()
    assert user is None or user.active_fractal_id is None


async def test_web_auth_by_name_is_refused_too(client, db):
    slug = await new_meeting(client, name="Findable by name")
    f = await row(db, slug)
    r = await client.post(f"{API}/web_auth?fractal_id=Findable%20by%20name", json={"web_id": "web-stranger-0002"})
    assert r.status_code == 409 and r.json()["code"] == "use_invite_page"
    assert await member_count(db, f.id) == 0


async def test_join_fractal_endpoint_is_refused_for_a_meeting(client, db):
    slug = await new_meeting(client)
    f = await row(db, slug)
    user = User(username="Mallory", telegram_id="web-x-0003")
    db.add(user)
    await db.commit()
    r = await client.post(f"{API}/join_fractal", json={"data": {"user_id": user.id, "fractal_id": f.id}})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["code"] == "managed_by_meeting" and r.json()["detail"]["invite_path"] == f"/m/{slug}"
    assert await member_count(db, f.id) == 0


async def test_join_fractal_service_refuses_and_names_the_invite_page(db):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())
    with pytest.raises(MeetingManagedError) as caught:
        await fractal_service.join_fractal(db, {"telegram_id": "web-stranger-0004", "username": "M"}, f.id)
    assert f"/m/{f.slug}" in str(caught.value) and caught.value.invite_path == f"/m/{f.slug}"
    assert isinstance(caught.value, ValueError)             # old callers that catch ValueError keep working
    assert await member_count(db, f.id) == 0


async def test_the_bots_join_command_refuses_with_a_friendly_message(db, db_factory, monkeypatch):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())

    async def sessions():
        async with db_factory() as session:
            yield session

    monkeypatch.setattr(handlers, "get_async_session", sessions)
    answers = []

    class Message:
        text = f"/join {f.id}"
        chat = SimpleNamespace(type=ChatType.PRIVATE, id=777000111)
        from_user = SimpleNamespace(id=777000111, full_name="Mal", username="mal")

        async def answer(self, text, **kwargs):
            answers.append((text, kwargs))

    class State:
        async def update_data(self, **kwargs):
            raise AssertionError("must not remember a fractal the person did not join")

    await handlers.cmd_join(Message(), State())
    assert len(answers) == 1
    text, kwargs = answers[0]
    assert "sign up" in text.lower() and f"/m/{f.slug}" in text and kwargs.get("parse_mode") is None
    button = kwargs["reply_markup"].inline_keyboard[0][0]
    assert button.url.endswith(f"/m/{f.slug}")
    assert await member_count(db, f.id) == 0


async def test_the_bots_start_fractal_command_refuses_a_meeting(db, db_factory, monkeypatch):
    f = await make_meeting(db, start=real_now() + DAY, now=real_now())

    async def sessions():
        async with db_factory() as session:
            yield session

    monkeypatch.setattr(handlers, "get_async_session", sessions)
    answers = []

    class Message:
        text = f"/start_fractal {f.id}"

        async def answer(self, text, **kwargs):
            answers.append(text)

        reply = answer

    await handlers.cmd_start_fractal(Message(), None, fractal_id=str(f.id))
    assert answers and "run by its host" in answers[0]
    assert (await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().all() == []


# ---------------------------------------------------------------- starting, closing, promoting

async def test_start_close_promote_routes_refuse_a_meeting(client, db):
    slug = await new_meeting(client)
    f = await row(db, slug)
    calls = [
        ("post", f"{API}/start_fractal/{f.id}", None),
        ("post", f"{API}/start_round", {"data": {"fractal_id": f.id, "level": 0, "members": []}}),
        ("post", f"{API}/close_round/{f.id}", None),
        ("post", f"{API}/promote_to_next_round", {"data": {"prev_round_id": 1, "fractal_id": f.id}}),
    ]
    for method, url, payload in calls:
        r = await getattr(client, method)(url, json=payload) if payload is not None else await getattr(client, method)(url)
        assert r.status_code == 409, (url, r.status_code, r.text)
        assert r.json()["detail"]["code"] == "managed_by_meeting"
    await db.refresh(f)
    assert f.status == "waiting"
    assert (await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().all() == []
    assert (await db.execute(select(Group).where(Group.fractal_id == f.id))).scalars().all() == []


async def test_those_routes_also_refuse_a_running_meeting(client, db):
    f = await make_meeting(db, group_size=3, min_participants=2)
    members = await sign_up_many(db, f, 6, START - 10 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    rounds_before = len((await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().all())
    assert (await client.post(f"{API}/close_round/{f.id}")).status_code == 409
    assert (await client.post(f"{API}/start_fractal/{f.id}")).status_code == 409
    await db.refresh(f)
    assert f.status == "open"
    assert len((await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().all()) == rounds_before


# ---------------------------------------------------------------- what must keep working

async def test_a_member_in_a_circle_can_still_use_web_auth(client, db):
    f = await make_meeting(db, group_size=3, min_participants=2)
    members = await sign_up_many(db, f, 6, START - 10 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)
    person = await db.get(User, members[0].user_id)
    payload = {"web_id": person.telegram_id, "display_name": "Person0"}      # what "Open my Circle" sends
    assert person.active_fractal_id is None                                  # never joined through the old path
    for _ in range(2):                                                       # the first call and every call after
        r = await client.post(f"{API}/web_auth?fractal_id={f.id}", json=payload)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "ok" and body["fractal_id"] == f.id and body["fractal_name"] == f.name
        assert body["group_id"] and body["round_id"] and body["user_status"] == "active"
        assert body["round_status"] == "open" and body["level"] == 0
    await db.refresh(person)
    assert person.active_fractal_id == f.id                                  # it is how the dashboard remembers the meeting


async def test_a_signed_up_member_can_open_the_meeting_before_it_starts(client, db):
    f = await make_meeting(db, start=real_now() + 3 * DAY, now=real_now())
    m = (await sign_up_many(db, f, 1, real_now()))[0]
    person = await db.get(User, m.user_id)
    r = await client.post(f"{API}/web_auth?fractal_id={f.id}", json={"web_id": person.telegram_id, "display_name": "P"})
    assert r.status_code == 200 and r.json()["fractal_id"] == f.id
    assert await member_count(db, f.id) == 1                                 # still the one member, status unchanged
    await db.refresh(m)
    assert m.status == "signed_up"


async def test_old_style_fractals_still_join_and_start_the_old_way(client, db):
    f = await old_fractal(db)
    assert not (f.meta or {}).get("meeting")
    r = await client.post(f"{API}/web_auth?fractal_id={f.id}", json={"web_id": "web-old-0005", "display_name": "Olga"})
    assert r.status_code == 200 and r.json()["fractal_id"] == f.id
    assert await member_count(db, f.id) == 1
    member = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == f.id))).scalars().one()
    assert member.status == "confirmed"                                       # old flow has no check-in
    # a second person, then the old start route
    await client.post(f"{API}/web_auth?fractal_id={f.id}", json={"web_id": "web-old-0006", "display_name": "Ola"})
    r = await client.post(f"{API}/start_fractal/{f.id}")
    assert r.status_code == 200 and r.json()["ok"] is True
    await db.refresh(f)
    assert f.status == "open"
    assert len((await db.execute(select(Round).where(Round.fractal_id == f.id))).scalars().all()) == 1
    r = await client.post(f"{API}/close_round/{f.id}")
    assert r.status_code == 200


async def test_old_style_join_service_unchanged(db):
    f = await old_fractal(db)
    user = await fractal_service.join_fractal(db, {"telegram_id": "web-old-0007", "username": "Olga"}, f.id)
    assert user.active_fractal_id == f.id and await member_count(db, f.id) == 1
    with pytest.raises(ValueError) as again:
        await fractal_service.join_fractal(db, {"telegram_id": "web-old-0007", "username": "Olga"}, f.id)
    assert "already a member" in str(again.value) and not isinstance(again.value, MeetingManagedError)
    started = await old_fractal(db, status="open")
    with pytest.raises(ValueError) as closed:
        await fractal_service.join_fractal(db, {"telegram_id": "web-old-0008", "username": "X"}, started.id)
    assert "not open for joining" in str(closed.value)
