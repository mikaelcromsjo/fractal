"""Telegram side of the meeting flow, with fakes only (no network, no real bot)."""
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatType
from sqlalchemy import select

from domain.slugs import generate_slug
from infrastructure.models import Contact, Fractal, FractalMember, User
from meeting_helpers import DAY, make_meeting
from services import meeting_service as meetings
from telegram import keyboards, meeting_link
from telegram.handlers import fractal_telegram as handlers

pytestmark = pytest.mark.asyncio
USER_ID = 777000999        # not in the reserved test-user range 20000-299999


def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


class FakeMessage:
    def __init__(self, text, user_id=USER_ID):
        self.text = text
        self.chat = SimpleNamespace(type=ChatType.PRIVATE, id=user_id)
        self.from_user = SimpleNamespace(id=user_id, full_name="Tina Telegram", username="tina")
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append((text, kwargs.get("reply_markup")))


class FakeBot:
    async def set_chat_menu_button(self, **kwargs):
        pass


@pytest.fixture
def bot_env(monkeypatch, db_factory):
    """cmd_start gets a fake bot and a database session from the test database."""
    import telegram.bot

    async def sessions():
        async with db_factory() as session:
            yield session

    monkeypatch.setattr(telegram.bot, "init_bot", lambda: (FakeBot(), None))
    monkeypatch.setattr(handlers, "get_async_session", sessions)


def buttons(markup):
    return [b for row in markup.inline_keyboard for b in row] if markup else []


async def start(text):
    message = FakeMessage(text)
    await handlers.cmd_start(message, None)
    return message


async def test_resolve_start_param_accepts_slug_and_numeric_id(db):
    f = await make_meeting(db, start=now() + DAY, now=now())
    assert (await meeting_link.resolve_start_fractal(db, f.slug)).id == f.id
    assert (await meeting_link.resolve_start_fractal(db, str(f.id))).id == f.id
    for bad in ("", "nonexist", "12345678901234", "abc", "999999"):
        assert await meeting_link.resolve_start_fractal(db, bad) is None


async def test_deep_link_with_slug_signs_up_through_the_new_flow(db, bot_env, telegram):
    f = await make_meeting(db, start=now() + 3 * DAY, now=now())
    message = await start(f"/start fractal_{f.slug}")
    assert message.answers == []                                           # the confirmation is the notify message
    assert ("signup_confirm" in [e for _, e in telegram.sent])             # sent through the normal channel
    member = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == f.id))).scalars().one()
    assert member.status == "signed_up"                                    # NOT confirmed: check-in is still needed
    user = await db.get(User, member.user_id)
    assert user.telegram_id == str(USER_ID)
    contact = (await db.execute(select(Contact).where(Contact.user_id == user.id))).scalars().one()
    assert contact.kind == "telegram" and contact.address == str(USER_ID) and contact.verified_at is not None


async def test_deep_link_with_numeric_id_also_uses_the_new_flow_for_meetings(db, bot_env, telegram):
    f = await make_meeting(db, start=now() + 3 * DAY, now=now())
    await start(f"/start fractal_{f.id}")
    members = (await db.execute(select(FractalMember).where(FractalMember.fractal_id == f.id))).scalars().all()
    assert [m.status for m in members] == ["signed_up"]


async def test_second_press_says_already_signed_up_and_offers_the_personal_page(db, bot_env, telegram):
    f = await make_meeting(db, start=now() + 3 * DAY, now=now())
    await start(f"/start fractal_{f.slug}")
    message = await start(f"/start fractal_{f.slug}")
    text, markup = message.answers[0]
    assert "already signed up" in text
    (button,) = buttons(markup)
    assert button.web_app is not None                                      # opens as a Mini App
    assert re.fullmatch(rf"https://fractal\.example/m/{f.slug}/me/[\w-]+", button.web_app.url)
    assert len((await db.execute(select(FractalMember))).scalars().all()) == 1


@pytest.mark.parametrize("status,words", [("cancelled", "cancelled"), ("open", "already started"), ("closed", "over")])
async def test_deep_link_for_meetings_that_cannot_be_joined(db, bot_env, telegram, status, words):
    f = await make_meeting(db, start=now() + DAY, now=now())
    f.status = status
    await db.commit()
    message = await start(f"/start fractal_{f.slug}")
    text, markup = message.answers[0]
    assert words in text
    assert buttons(markup)[0].url == f"https://fractal.example/m/{f.slug}"
    assert (await db.execute(select(FractalMember))).first() is None


async def test_deep_link_for_an_old_style_fractal_keeps_the_old_path(db, bot_env, telegram):
    old = Fractal(name="Old one", description="d", start_date=now() + DAY, status="waiting",
                  meta={"round_time": 10}, slug=generate_slug())
    db.add(old)
    await db.commit()
    for param in (str(old.id), old.slug):
        message = await start(f"/start fractal_{param}")
        text, markup = message.answers[0]
        assert "Sign up for Fractal Meeting" in text
        assert buttons(markup)[0].callback_data == f"join:{old.id}"           # the old in-chat join, not signup_telegram
    assert (await db.execute(select(FractalMember))).first() is None


async def test_deep_link_unknown_or_malformed(db, bot_env, telegram):
    assert "not found" in (await start("/start fractal_nonexist")).answers[0][0]
    assert "Invalid" in (await start("/start fractal_!!")).answers[0][0]
    assert (await db.execute(select(User))).first() is None


async def test_create_button_opens_the_web_form_as_a_mini_app():
    (button,) = buttons(keyboards.create_meeting_markup())
    assert button.web_app.url.endswith("/m/new")
    for markup in (keyboards.help_menu(), keyboards.create_keyboard(), keyboards.default_menu(private=True)):
        urls = [b.web_app.url for b in buttons(markup) if b.web_app]
        assert any(u.endswith("/m/new") for u in urls)
        assert all(b.callback_data != "cmd:create_fractal" for b in buttons(markup))


async def test_old_create_dialog_is_gone():
    from telegram import states
    assert not hasattr(states, "CreateFractal")
    for name in ("cmd_create_fractal", "fsm_get_name", "fsm_get_start_date", "parse_start_date", "handle_timezone"):
        assert not hasattr(handlers, name), name
    assert hasattr(handlers, "cb_start_create_fractal")       # old buttons in old chats now open the web form


async def test_share_to_group_button_keeps_working_with_the_new_link():
    plain = keyboards.share_to_group_button(12)
    assert buttons(plain)[0].callback_data == "join:12" and buttons(plain)[1].switch_inline_query == "share fractal_12"
    new = keyboards.share_to_group_button("abcd2345", invite_url="https://fractal.example/m/abcd2345")
    assert buttons(new)[0].url == "https://fractal.example/m/abcd2345"
    assert buttons(new)[1].switch_inline_query == "share fractal_abcd2345"


async def test_inline_share_card_uses_the_invite_page(db):
    f = await make_meeting(db, start=now() + DAY, now=now(), name="Park talk", description="About the park")
    result = handlers.meeting_share_result(f)
    text = result.input_message_content.message_text
    assert f"https://fractal.example/m/{f.slug}" in text and "Park talk" in text
    assert [b.url for b in buttons(result.reply_markup)] == [
        f"https://fractal.example/m/{f.slug}", f"https://t.me/FractalCircleBot?start=fractal_{f.slug}"]


async def test_reminder_messages_carry_the_personal_link_as_a_web_app_button(db):
    """The Telegram adapter turns the personal link into a Mini App button (checked with a fake bot)."""
    import sys, types
    from services import notify as notify_module, messages
    sent = {}

    class Bot:
        async def send_message(self, chat_id, text, reply_markup=None):
            sent.update(chat_id=chat_id, text=text, markup=reply_markup)

    fake = types.ModuleType("telegram.service")
    fake.bot = Bot()
    original = sys.modules.get("telegram.service")
    sys.modules["telegram.service"] = fake
    try:
        message = messages.render("checkin_open", {"name": "X", "first_name": "T", "start_utc": "soon",
                                                   "checkin_closes_utc": "later", "personal_url": "https://fractal.example/m/abcd2345/me/tok"})
        user = User(username="T", telegram_id=str(USER_ID))
        recipient = notify_module.Recipient(user=user)
        assert await notify_module.TelegramAdapter().send(recipient, message, db=db) is True
    finally:
        if original is not None:
            sys.modules["telegram.service"] = original
        else:
            del sys.modules["telegram.service"]
    (button,) = buttons(sent["markup"])
    assert button.web_app.url == "https://fractal.example/m/abcd2345/me/tok" and sent["chat_id"] == USER_ID


# ---------------------------------------------------------------- tokens stay out of the access log

def test_log_filter_hides_tokens_in_paths():
    import logging
    from services import logredact
    token = "HuUE_zQVBUCYCzlKGq7TrF0VE_M-DXTW"
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("1.2.3.4:5", "GET", f"/m/abcd2345/host/{token}", "1.1", 200), None)
    assert logredact.RedactTokens().filter(record) is True
    line = record.getMessage()
    assert token not in line and "/m/abcd2345/host/<token>" in line
    for path in (f"/m/abcd2345/me/{token}/confirm", f"/api/v1/meetings/abcd2345/me/{token}", f"/m/abcd2345/verify/12.{token}"):
        assert token not in logredact.redact(path)
    assert logredact.redact("/m/abcd2345") == "/m/abcd2345"          # slugs are public, left alone
    logredact.install()
    logredact.install()
    assert sum(isinstance(f, logredact.RedactTokens) for f in logging.getLogger("uvicorn.access").filters) == 1
