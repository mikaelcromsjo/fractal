# app/services/notify.py
"""Send an event (see services/messages.py) to people, on every channel they can be reached.

    results = await notify(db, user_ids, "reminder_1d", ctx, fractal_id=f.id,
                           per_user={uid: {"personal_url": ...}})

* Channels are adapters. An adapter says where a person can be reached
  (`address(recipient, spec)`, None = not on this channel) and sends
  (`await send(recipient, message, db=db) -> bool`). To add WhatsApp or Discord,
  write one class like TelegramAdapter and add it to ADAPTERS.
* Idempotent: before sending, a row (fractal, user, event, channel) is inserted into
  notification_log with ON CONFLICT DO NOTHING; only the caller whose insert won
  sends. If sending fails the row is removed again so a later poll retries.
  An adapter raises Undeliverable for permanent failures (row is kept: no retry).
  Pass dedupe=False for one-off messages (the host's "message everyone").
* Test users (numeric Telegram ids 20000-299999) are never contacted on any channel.
* DEMO GUARD: a demo meeting (meta["demo"], services/demo_service.py) never delivers anything, on any channel, whatever
  the settings (SMTP configured or not). Its messages are only recorded in notification_log with channel "demo"
  (that is what makes the poller's reminders idempotent, and what the demo shows as "the reminders that would have
  gone out"). People whose telegram_id starts with "demo-" are never contacted either, in any meeting.
* Results: {user_id: {channel: "sent" | "duplicate" | "failed" | "undeliverable"}}.
  Nothing here logs email addresses, tokens or message bodies.
"""
import asyncio
import logging
import re
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Dict, Iterable, List, Optional, Protocol
from urllib.parse import urlparse

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from infrastructure.models import Contact, Fractal, NotificationLog, Outbox, User
from services import tokens
from services.messages import EventSpec, Message, event_spec, one_line, render

logger = logging.getLogger(__name__)

TEST_USER_ID_RANGE = range(20000, 300000)  # numeric telegram ids reserved for test users
# Plain addresses only: ASCII letters, digits and a few safe symbols before the @ (no quotes, spaces, control
# characters, brackets or display names), a normal host name after it (a non-ASCII host is turned into punycode).
_LOCAL_RE = re.compile(r"^[A-Za-z0-9._%+'&=-]{1,64}$")
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class Undeliverable(Exception):
    """Permanent failure on a channel (blocked bot, unknown chat): do not retry."""


# ---------------------------------------------------------------- identity helpers

def numeric_telegram_id(user) -> Optional[int]:
    """The Telegram chat id of a user, or None for web guests ("web-<uuid>") and
    email users ("email-<uuid>"), whose telegram_id is not a number."""
    raw = getattr(user, "telegram_id", None)
    if raw is None:
        return None
    raw = str(raw).strip()
    return int(raw) if raw.isdigit() and len(raw) < 16 else None


def is_test_user(user) -> bool:
    return numeric_telegram_id(user) in TEST_USER_ID_RANGE


DEMO_CHANNEL = "demo"      # notification_log channel of a message a demo meeting did NOT send
DEMO_ID_PREFIX = "demo-"   # telegram_id of every person a demo makes (seeded people and the visitor)


def is_demo_user(user) -> bool:
    return str(getattr(user, "telegram_id", None) or "").startswith(DEMO_ID_PREFIX)


def normalize_email(raw) -> Optional[str]:
    """Lower-cased address, or None if it is not a plain, safe address
    (no spaces, no CR/LF or other control characters, no display-name tricks, no look-alike letters
    before the @; a non-ASCII domain is returned in its ASCII (punycode) form)."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    if not value or len(value) > 254 or value.count("@") != 1:
        return None
    local, domain = value.split("@")
    if not _LOCAL_RE.match(local) or local.startswith(".") or local.endswith(".") or ".." in local:
        return None
    if not domain.isascii():
        try:
            domain = domain.encode("idna").decode("ascii")
        except UnicodeError:
            return None
    labels = domain.split(".")
    if len(labels) < 2 or len(domain) > 253 or not all(_LABEL_RE.match(label) for label in labels):
        return None
    if labels[-1].isdigit():
        return None  # "a@127.0.0.1"-style: not a mail domain
    return f"{local}@{domain}"


@dataclass
class Recipient:
    user: User
    contacts: List[Contact] = field(default_factory=list)
    email_off: bool = False   # this person pressed "stop emails for this meeting" (see notify)

    @property
    def user_id(self) -> int:
        return self.user.id

    @property
    def first_name(self) -> str:
        parts = (self.user.username or "").split()
        return parts[0][:40] if parts else "there"

    def email_address(self, verified_only: bool = True) -> Optional[str]:
        """Best email: verified ones first (oldest first)."""
        mails = sorted((c for c in self.contacts if c.kind == "email"), key=lambda c: c.id)
        verified = [c for c in mails if c.verified_at]
        pool = verified if verified_only else (verified or mails)
        for contact in pool:
            if normalize_email(contact.address):
                return contact.address
        return None

    def telegram_chat_id(self) -> Optional[int]:
        for c in self.contacts:
            if c.kind == "telegram" and c.address.isdigit():
                return int(c.address)
        return numeric_telegram_id(self.user)


# ---------------------------------------------------------------- adapters

class Adapter(Protocol):
    channel: str

    def address(self, recipient: Recipient, spec: EventSpec) -> Optional[str]:
        """Where to reach this person on this channel, None if not at all."""

    async def send(self, recipient: Recipient, message: Message, *, db: AsyncSession) -> bool:
        """True = delivered / handed over. False = failed, try again later.
        Raise Undeliverable for permanent failures."""


class TelegramAdapter:
    channel = "telegram"

    def address(self, recipient, spec):
        chat_id = recipient.telegram_chat_id()
        if chat_id is None or chat_id in TEST_USER_ID_RANGE:
            return None
        return str(chat_id)

    async def send(self, recipient, message, *, db):
        from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
        from telegram.service import bot  # imported late: creating the Bot needs a token

        markup = None
        if message.link and message.link.startswith("https://"):
            markup = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=message.link_label or "Open", web_app=WebAppInfo(url=message.link))
            ]])
        try:
            await bot.send_message(chat_id=recipient.telegram_chat_id(), text=message.text[:4000],
                                   reply_markup=markup)
            return True
        except (TelegramForbiddenError, TelegramBadRequest) as exc:
            raise Undeliverable(type(exc).__name__) from exc


class WebAdapter:
    """Live push to a dashboard that is open right now (existing websocket clients).
    Not connected = not reachable on this channel; no log row, no retry."""
    channel = "web"

    def address(self, recipient, spec):
        from states import connected_clients
        key = str(recipient.user.telegram_id or "")
        return key if key and connected_clients.get(key) else None

    async def send(self, recipient, message, *, db):
        from fastapi.websockets import WebSocketState
        from states import connected_clients

        event = {"type": message.event, "message": message.text, "link": message.link,
                 "timestamp": datetime.now(timezone.utc).isoformat()}
        delivered = False
        for ws in list(connected_clients.get(str(recipient.user.telegram_id), [])):
            try:
                if ws.client_state == WebSocketState.CONNECTED:
                    await ws.send_json(event)
                    delivered = True
            except Exception:
                logger.info("web push failed for a connection (user %s)", recipient.user_id)
        return delivered


class EmailAdapter:
    channel = "email"

    def address(self, recipient, spec):
        if recipient.email_off:
            return None
        return recipient.email_address(verified_only=spec.verified_only)

    async def send(self, recipient, message, *, db):
        to_address = self.address(recipient, event_spec(message.event))
        if not to_address:
            return False
        if not settings.SMTP_HOST:
            db.add(Outbox(to_address=to_address, subject=one_line(message.subject)[:500],
                          body_text=message.email_text(), body_html=message.email_html()))
            await db.commit()
            return True
        email = build_email(message, to_address)
        try:
            await asyncio.to_thread(_deliver_smtp, email)
            return True
        except Exception as exc:  # network, auth, refused recipient ...
            logger.warning("SMTP delivery failed for user %s: %s", recipient.user_id, type(exc).__name__)
            return False


def _from_address() -> str:
    if settings.EMAIL_FROM:
        return one_line(settings.EMAIL_FROM)
    host = urlparse(settings.public_base_url).hostname or "localhost"
    return f"Fractal <noreply@{host}>"


def build_email(message: Message, to_address: str) -> EmailMessage:
    """Plain + HTML email. Header values are flattened to one line; the address
    must pass normalize_email (so no CR/LF can reach a header)."""
    if normalize_email(to_address) != to_address.strip().lower():
        raise ValueError("invalid recipient address")
    email = EmailMessage()
    email["Subject"] = one_line(message.subject)[:200]
    email["From"] = _from_address()
    email["To"] = to_address.strip()
    email["Date"] = formatdate(localtime=False)
    email["Message-ID"] = make_msgid(domain=urlparse(settings.public_base_url).hostname or "localhost")
    email["Auto-Submitted"] = "auto-generated"
    if message.stop_url:
        # One click in the mail client's own "unsubscribe" button (RFC 8058). The URL is ours (https, no CR/LF).
        email["List-Unsubscribe"] = f"<{one_line(message.stop_url)}>"
        email["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    email.set_content(message.email_text())
    email.add_alternative(message.email_html(), subtype="html")
    return email


def _deliver_smtp(email: EmailMessage) -> None:
    """Blocking SMTP delivery; call through asyncio.to_thread."""
    port = int(settings.SMTP_PORT)
    if port == 465:
        server = smtplib.SMTP_SSL(settings.SMTP_HOST, port, timeout=20)
    else:
        server = smtplib.SMTP(settings.SMTP_HOST, port, timeout=20)
    with server:
        if port != 465 and server.has_extn("starttls"):
            server.starttls()
        if settings.SMTP_USER:
            server.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        server.send_message(email)


ADAPTERS: List[Adapter] = [TelegramAdapter(), EmailAdapter(), WebAdapter()]


# ---------------------------------------------------------------- notify

OPTOUT_KIND = "optout_email"  # notification_log kind: "no more emails from this meeting" (channel email)


async def _load_recipients(db: AsyncSession, user_ids: Iterable[int], fractal_id: Optional[int] = None) -> Dict[int, Recipient]:
    ids = list(dict.fromkeys(user_ids))
    if not ids:
        return {}
    users = (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()
    recipients = {u.id: Recipient(user=u) for u in users}
    contacts = (await db.execute(select(Contact).where(Contact.user_id.in_(ids)))).scalars().all()
    for c in contacts:
        recipients[c.user_id].contacts.append(c)
    if fractal_id is not None:
        stopped = (await db.execute(select(NotificationLog.user_id).where(
            NotificationLog.fractal_id == fractal_id, NotificationLog.kind == OPTOUT_KIND,
            NotificationLog.user_id.in_(ids)))).scalars().all()
        for user_id in stopped:
            if user_id in recipients:
                recipients[user_id].email_off = True
    return recipients


async def _claim(db: AsyncSession, fractal_id: int, user_id: int, kind: str, channel: str) -> bool:
    """True if this caller is the first to log (fractal, user, kind, channel)."""
    stmt = (
        pg_insert(NotificationLog)
        .values(fractal_id=fractal_id, user_id=user_id, kind=kind, channel=channel)
        .on_conflict_do_nothing(constraint="uq_notification_once")
        .returning(NotificationLog.id)
    )
    won = (await db.execute(stmt)).scalar_one_or_none() is not None
    await db.commit()
    return won


async def _release(db: AsyncSession, fractal_id: int, user_id: int, kind: str, channel: str) -> None:
    await db.execute(delete(NotificationLog).where(
        NotificationLog.fractal_id == fractal_id, NotificationLog.user_id == user_id,
        NotificationLog.kind == kind, NotificationLog.channel == channel))
    await db.commit()


def _stop_ctx(ctx: dict, fractal_id: int, user_id: int) -> dict:
    """The personal "stop emails for this meeting" link, when the message belongs to a meeting page (ctx has its slug)."""
    slug = ctx.get("slug")
    if not slug:
        return {}
    base = (settings.public_base_url or "").rstrip("/")
    return {"stop_url": f"{base}/m/{slug}/stop/{tokens.stop_token(fractal_id, user_id)}"}


async def notify(
    db: AsyncSession,
    user_ids: Iterable[int],
    event: str,
    ctx: dict,
    *,
    fractal_id: int,
    per_user: Optional[Dict[int, dict]] = None,
    dedupe: bool = True,
    adapters: Optional[List[Adapter]] = None,
) -> Dict[int, Dict[str, str]]:
    spec = event_spec(event)
    adapters = ADAPTERS if adapters is None else adapters
    per_user = per_user or {}
    recipients = await _load_recipients(db, user_ids, fractal_id)
    results: Dict[int, Dict[str, str]] = {}
    fractal = await db.get(Fractal, fractal_id)
    demo = bool(fractal is not None and (fractal.meta or {}).get("demo"))

    for user_id, recipient in recipients.items():
        if is_test_user(recipient.user):
            continue
        if demo:
            # Hard guard: no adapter is even asked. Only the record that "this would have been sent".
            if dedupe:
                won = await _claim(db, fractal_id, user_id, event, DEMO_CHANNEL)
                results[user_id] = {DEMO_CHANNEL: "suppressed" if won else "duplicate"}
            else:
                results[user_id] = {DEMO_CHANNEL: "suppressed"}
            continue
        if is_demo_user(recipient.user):
            continue
        message = None
        for adapter in adapters:
            if adapter.address(recipient, spec) is None:
                continue
            if message is None:
                message = render(event, {**ctx, "first_name": recipient.first_name,
                                         **_stop_ctx(ctx, fractal_id, user_id), **per_user.get(user_id, {})})
            status = await _deliver(db, adapter, recipient, message, fractal_id, dedupe)
            results.setdefault(user_id, {})[adapter.channel] = status
    return results


async def _deliver(db, adapter, recipient, message: Message, fractal_id: int, dedupe: bool) -> str:
    user_id, kind, channel = recipient.user_id, message.event, adapter.channel
    if dedupe and not await _claim(db, fractal_id, user_id, kind, channel):
        return "duplicate"
    try:
        ok = await adapter.send(recipient, message, db=db)
    except Undeliverable as exc:
        logger.info("undeliverable %s/%s to user %s: %s", kind, channel, user_id, exc)
        return "undeliverable"
    except Exception as exc:
        logger.warning("sending %s/%s to user %s failed: %s", kind, channel, user_id, type(exc).__name__)
        ok = False
    if ok:
        return "sent"
    if dedupe:
        await _release(db, fractal_id, user_id, kind, channel)
    return "failed"
