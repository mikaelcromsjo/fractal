"""Guards the demo work added: nothing is delivered for a demo (even with SMTP configured), the server-side lock on new
ideas (meetings only), and the poller's helper that the old fractals still use unchanged."""
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from config.settings import settings
from conftest import RecordingAdapter
from infrastructure.models import Contact, Fractal, NotificationLog, Outbox, Round, User
from services import demo_service, fractal_service, notify as notify_module
from services.notify import notify
from test_guidance import started_meeting

pytestmark = pytest.mark.asyncio
CTX = {"name": "Town hall", "start_utc": "soon", "invite_url": "https://x/m/a", "ics_url": "https://x/a.ics"}


async def with_address(db, telegram_id, address):
    u = User(username="Eve", telegram_id=telegram_id)
    db.add(u)
    await db.flush()
    db.add(Contact(user_id=u.id, kind="email", address=address, verified_at=datetime(2027, 1, 1, tzinfo=timezone.utc)))
    await db.commit()
    return u


async def test_a_demo_meeting_delivers_nothing_even_with_smtp_and_a_real_address(db, monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.invalid")        # SMTP "configured"
    sent = []
    monkeypatch.setattr(notify_module, "_deliver_smtp", lambda email: sent.append(email))
    f = (await demo_service.create_demo(db, "standard", seed=1)).fractal
    victim = await with_address(db, "12345", "someone@example.com")          # even a real address and a real Telegram id
    rec_tg, rec_web = RecordingAdapter("telegram"), RecordingAdapter("web")
    ids = [victim.id] + [u for u in (await db.execute(select(User.id).where(User.other_id == f"demo:{f.id}"))).scalars().all()]
    results = await notify(db, ids, "reminder_1d", CTX, fractal_id=f.id, adapters=[rec_tg, rec_web, *notify_module.ADAPTERS])
    assert sent == [] and rec_tg.sent == [] and rec_web.sent == []
    assert (await db.execute(select(func.count()).select_from(Outbox))).scalar_one() == 0
    assert {r for v in results.values() for r in v} == {"demo"} and set(v["demo"] for v in results.values()) == {"suppressed"}
    channels = set((await db.execute(select(NotificationLog.channel).where(NotificationLog.fractal_id == f.id))).scalars().all())
    assert channels == {"demo"}
    again = await notify(db, ids, "reminder_1d", CTX, fractal_id=f.id)       # the same event again: recorded once
    assert {v["demo"] for v in again.values()} == {"duplicate"}


async def test_a_demo_person_in_a_real_meeting_is_never_contacted(db, monkeypatch):
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.invalid")
    sent = []
    monkeypatch.setattr(notify_module, "_deliver_smtp", lambda email: sent.append(email))
    real = Fractal(name="N", description="", start_date=datetime(2027, 1, 1, tzinfo=timezone.utc), status="waiting",
                   meta={"meeting": True}, slug="abcd2345")
    db.add(real)
    await db.commit()
    ghost = await with_address(db, "demo-1111-2222", "ghost@example.com")
    rec = RecordingAdapter()
    results = await notify(db, [ghost.id], "reminder_1d", CTX, fractal_id=real.id, adapters=[rec])
    assert results == {} and rec.sent == [] and sent == []


async def test_a_real_meeting_still_delivers(db):
    real = Fractal(name="N", description="", start_date=datetime(2027, 1, 1, tzinfo=timezone.utc), status="waiting",
                   meta={"meeting": True}, slug="abcd2345")
    db.add(real)
    u = User(username="Tess", telegram_id="400000")
    db.add(u)
    await db.commit()
    rec = RecordingAdapter()
    results = await notify(db, [u.id], "reminder_1d", CTX, fractal_id=real.id, adapters=[rec])
    assert [uid for uid, _ in rec.sent] == [u.id] and results[u.id]["telegram"]


async def test_new_ideas_are_locked_after_half_time_in_a_meeting_and_in_the_last_round(db, client):
    f, members, groups = await started_meeting(db, people=6, group_size=3)
    g = groups[0]
    uid = (await db.execute(select(func.min(User.id)))).scalar_one()
    rnd_id = g.round_id
    await fractal_service.create_proposal(db, f.id, g.id, rnd_id, "Before half time", "ok", members[0].user_id)   # allowed
    await fractal_service.round_half_way_service(db, f.id)
    with pytest.raises(fractal_service.ProposalsLocked):
        await fractal_service.create_proposal(db, f.id, g.id, rnd_id, "Late", "no", members[0].user_id)
    r = await client.post("/api/v1/fractals/create_proposal", json={
        "fractal_id": f.id, "group_id": g.id, "round_id": rnd_id, "title": "Late", "body": "no", "creator_user_id": members[0].user_id})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "proposals_locked"


async def test_old_fractals_are_never_locked(db):
    old = Fractal(name="Old", description="", start_date=datetime(2027, 1, 1, tzinfo=timezone.utc), status="open", meta={"round_time": 10})
    db.add(old)
    await db.commit()
    rnd = Round(fractal_id=old.id, level=1, status="vote")
    db.add(rnd)
    await db.commit()
    await fractal_service.refuse_late_proposal(db, old.id, rnd.id)            # no error
