"""notify(): channels, idempotency, test users, SMTP / outbox, header safety."""
import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from conftest import RecordingAdapter
from infrastructure.models import Contact, Fractal, NotificationLog, Outbox, User
from services import notify as notify_module
from services.notify import Undeliverable, notify, numeric_telegram_id

pytestmark = pytest.mark.asyncio
CTX = {"name": "Town hall", "start_utc": "soon", "invite_url": "https://x/m/a", "ics_url": "https://x/a.ics"}


async def meeting_row(db):
    f = Fractal(name="N", description="", start_date=datetime(2027, 1, 1, tzinfo=timezone.utc), status="waiting",
                meta={"meeting": True}, slug="abcd2345")
    db.add(f)
    await db.commit()
    return f


async def telegram_user(db, telegram_id, name="Tess"):
    u = User(username=name, telegram_id=str(telegram_id))
    db.add(u)
    await db.commit()
    return u


async def email_user(db, address, verified=True, name="Eve"):
    u = User(username=name, telegram_id="email-1234")
    db.add(u)
    await db.flush()
    db.add(Contact(user_id=u.id, kind="email", address=address,
                   verified_at=datetime(2027, 1, 1, tzinfo=timezone.utc) if verified else None))
    await db.commit()
    return u


async def test_test_users_are_never_contacted_but_neighbours_are(db):
    f = await meeting_row(db)
    rec = RecordingAdapter()
    ids = {}
    for tg in (19999, 20000, 150000, 299999, 300000):
        ids[tg] = (await telegram_user(db, tg)).id
    results = await notify(db, list(ids.values()), "reminder_1d", CTX, fractal_id=f.id, adapters=[rec])
    assert {uid for uid, _ in rec.sent} == {ids[19999], ids[300000]}
    assert set(results) == {ids[19999], ids[300000]}


async def test_non_numeric_telegram_ids_do_not_crash(db):
    f = await meeting_row(db)
    web = await telegram_user(db, "web-5f1c0d6e-1111-2222-3333-444455556666")
    mail = await email_user(db, "eve@example.com")
    odd = await telegram_user(db, "12abc")
    empty = User(username="x", telegram_id=None)
    db.add(empty)
    await db.commit()
    rec = RecordingAdapter()
    results = await notify(db, [web.id, mail.id, odd.id, empty.id], "reminder_1d", CTX, fractal_id=f.id,
                           adapters=[rec, notify_module.EmailAdapter()])
    assert rec.sent == []                               # nobody here has a Telegram chat
    assert results == {mail.id: {"email": "sent"}}
    assert numeric_telegram_id(web) is None and numeric_telegram_id(odd) is None and numeric_telegram_id(empty) is None


async def test_second_notify_for_the_same_event_sends_nothing(db):
    f = await meeting_row(db)
    u = await telegram_user(db, 555001)
    rec = RecordingAdapter()
    first = await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[rec])
    second = await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[rec])
    other = await notify(db, [u.id], "reminder_3d", CTX, fractal_id=f.id, adapters=[rec])
    assert first == {u.id: {"telegram": "sent"}} and second == {u.id: {"telegram": "duplicate"}}
    assert other == {u.id: {"telegram": "sent"}}
    assert len(rec.sent) == 2
    rows = (await db.execute(select(NotificationLog))).scalars().all()
    assert sorted(r.kind for r in rows) == ["reminder_1d", "reminder_3d"]


async def test_dedupe_false_always_sends(db):
    f = await meeting_row(db)
    u = await telegram_user(db, 555002)
    rec = RecordingAdapter()
    for _ in range(2):
        await notify(db, [u.id], "host_message", {**CTX, "message": "hi"}, fractal_id=f.id, adapters=[rec], dedupe=False)
    assert len(rec.sent) == 2
    assert (await db.execute(select(NotificationLog))).scalars().all() == []


async def test_two_concurrent_callers_send_once(db_factory, db):
    f = await meeting_row(db)
    u = await telegram_user(db, 555003)
    rec = RecordingAdapter()

    async def run():
        async with db_factory() as session:
            return await notify(session, [u.id], "checkin_open", CTX, fractal_id=f.id, adapters=[rec])

    results = await asyncio.gather(*[run() for _ in range(4)])
    assert len(rec.sent) == 1
    assert sorted(r[u.id]["telegram"] for r in results) == ["duplicate"] * 3 + ["sent"]


async def test_failed_send_is_retried_next_time_but_undeliverable_is_not(db):
    f = await meeting_row(db)
    u = await telegram_user(db, 555004)
    failing = RecordingAdapter(result=False)
    assert (await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[failing]))[u.id] == {"telegram": "failed"}
    assert (await db.execute(select(NotificationLog))).scalars().all() == []
    exploding = RecordingAdapter(result=RuntimeError("boom"))
    assert (await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[exploding]))[u.id] == {"telegram": "failed"}
    ok = RecordingAdapter()
    assert (await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[ok]))[u.id] == {"telegram": "sent"}
    gone = await telegram_user(db, 555005)
    blocked = RecordingAdapter(result=Undeliverable("blocked"))
    assert (await notify(db, [gone.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[blocked]))[gone.id] == {"telegram": "undeliverable"}
    assert (await notify(db, [gone.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[ok]))[gone.id] == {"telegram": "duplicate"}


async def test_a_new_chat_app_is_one_class(db):
    class Smoke:
        channel = "smoke"
        def __init__(self): self.got = []
        def address(self, recipient, spec): return "sig"
        async def send(self, recipient, message, *, db): self.got.append(message.subject); return True

    f = await meeting_row(db)
    u = await telegram_user(db, "web-xyz")
    smoke = Smoke()
    assert (await notify(db, [u.id], "cancelled", CTX, fractal_id=f.id, adapters=[smoke]))[u.id] == {"smoke": "sent"}
    assert smoke.got == ["Cancelled: Town hall"]


async def test_email_goes_to_outbox_without_smtp_and_unverified_only_for_signup_mail(db):
    f = await meeting_row(db)
    u = await email_user(db, "new@example.com", verified=False)
    ads = [notify_module.EmailAdapter()]
    assert await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=ads) == {}
    assert (await db.execute(select(Outbox))).scalars().all() == []
    assert await notify(db, [u.id], "signup_confirm", CTX, fractal_id=f.id, adapters=ads) == {u.id: {"email": "sent"}}
    row = (await db.execute(select(Outbox))).scalars().one()
    assert row.to_address == "new@example.com" and row.sent_at is None and row.error is None
    assert row.subject == "You are signed up: Town hall" and "Town hall" in row.body_text and "<p>" in row.body_html


async def test_hostile_names_cannot_inject_headers_or_html(db):
    f = await meeting_row(db)
    u = await email_user(db, "eve@example.com", name="<i>Eve</i>\r\nBcc: x@y.zz")
    hostile = {**CTX, "name": "Party\r\nBcc: spy@example.com <script>x</script>"}
    await notify(db, [u.id], "reminder_1d", hostile, fractal_id=f.id, adapters=[notify_module.EmailAdapter()])
    row = (await db.execute(select(Outbox))).scalars().one()
    assert "\n" not in row.subject and "\r" not in row.subject
    assert "<script>" not in row.body_html and "<i>" not in row.body_html


async def test_smtp_mode_sends_through_smtplib_off_the_event_loop(db, monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")
    monkeypatch.setattr(settings, "SMTP_PORT", 587)
    monkeypatch.setattr(settings, "SMTP_USER", "mailer")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", "pw")
    monkeypatch.setattr(settings, "EMAIL_FROM", "Fractal <hello@fractal.example>")
    sent = []
    loops = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None): sent.append(("connect", host, port))
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def has_extn(self, name): return name == "starttls"
        def starttls(self): sent.append(("starttls",))
        def login(self, user, password): sent.append(("login", user))
        def send_message(self, msg):
            try:
                asyncio.get_running_loop(); loops.append("in-loop")
            except RuntimeError:
                loops.append("thread")
            sent.append(("msg", msg["To"], msg["From"], msg["Subject"]))

    monkeypatch.setattr(notify_module.smtplib, "SMTP", FakeSMTP)
    f = await meeting_row(db)
    u = await email_user(db, "eve@example.com")
    result = await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[notify_module.EmailAdapter()])
    assert result == {u.id: {"email": "sent"}}
    assert ("starttls",) in sent and ("login", "mailer") in sent
    assert ("msg", "eve@example.com", "Fractal <hello@fractal.example>", "Tomorrow: Town hall") in sent
    assert loops == ["thread"]
    assert (await db.execute(select(Outbox))).scalars().all() == []     # real mail leaves no copy


async def test_smtp_failure_is_a_failed_send_that_is_retried(db, monkeypatch):
    from config.settings import settings
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")

    def refuse(*a, **k):
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(notify_module.smtplib, "SMTP", refuse)
    f = await meeting_row(db)
    u = await email_user(db, "eve@example.com")
    result = await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[notify_module.EmailAdapter()])
    assert result == {u.id: {"email": "failed"}}
    assert (await db.execute(select(NotificationLog))).scalars().all() == []


async def test_users_with_telegram_and_email_get_both(db):
    f = await meeting_row(db)
    u = await telegram_user(db, 555010)
    db.add(Contact(user_id=u.id, kind="email", address="both@example.com", verified_at=datetime(2027, 1, 1, tzinfo=timezone.utc)))
    await db.commit()
    rec = RecordingAdapter()
    result = await notify(db, [u.id], "reminder_1d", CTX, fractal_id=f.id, adapters=[rec, notify_module.EmailAdapter()])
    assert result == {u.id: {"telegram": "sent", "email": "sent"}}
