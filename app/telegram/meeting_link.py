# app/telegram/meeting_link.py
"""Telegram side of the new meeting flow, kept free of aiogram handler plumbing so it can be tested with fakes.

  * resolve_start_fractal   `/start fractal_<id|slug>` -> the Fractal (numeric ids and 8-letter slugs both work)
  * meeting_start_reply     what to do when that fractal is a new-flow meeting: sign the person up through
                            meeting_service.signup_telegram (a Contact(kind="telegram") and a member, check-in
                            required) instead of the old join_fractal, which would skip check-in.
  * create_meeting_url      the web form the "Create" button opens as a Mini App
Old-style fractals (no meta["meeting"]) never come through meeting_start_reply: the bot keeps the old path for them.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from domain.slugs import looks_like_slug
from infrastructure.models import Fractal
from services import meeting_service as meetings


def create_meeting_url() -> str:
    return f"{settings.public_base_url.rstrip('/')}/m/new"


async def resolve_start_fractal(db: AsyncSession, param: str) -> Optional[Fractal]:
    """The fractal a start parameter (the part after "fractal_") points at, or None.
    8-letter slug first, then a plain number (the old numeric id)."""
    param = (param or "").strip()
    if looks_like_slug(param):
        fractal = (await db.execute(select(Fractal).where(Fractal.slug == param))).scalars().first()
        if fractal is not None:
            return fractal
    if param.isdigit() and len(param) < 10:
        return (await db.execute(select(Fractal).where(Fractal.id == int(param)))).scalars().first()
    return None


@dataclass
class StartReply:
    text: Optional[str]            # None: nothing more to say (the sign-up confirmation was already sent)
    button_text: Optional[str] = None
    button_url: Optional[str] = None
    web_app: bool = False          # True: open as a Mini App button (personal page); False: plain link


async def meeting_start_reply(db: AsyncSession, fractal: Fractal, telegram_id, name: Optional[str] = None,
                              now: Optional[datetime] = None) -> StartReply:
    """Sign a Telegram user up for a new-flow meeting and say what to do next."""
    if fractal.status not in meetings.CAN_SIGN_UP:
        texts = {
            "open": "This meeting has already started, so sign-up is closed.",
            "opening": "This meeting has already started, so sign-up is closed.",
            "closed": "This meeting is over.",
            "cancelled": "This meeting was cancelled by the host.",
        }
        return StartReply(f"{fractal.name}\n\n{texts.get(fractal.status, 'Sign-up is closed.')}",
                          "See the meeting page", meetings.invite_url(fractal))
    try:
        result = await meetings.signup_telegram(db, fractal, str(telegram_id), name, now=now)
    except meetings.Invalid:
        return StartReply("Sorry, I could not sign you up from this chat. Please use the sign-up page instead.",
                          "Open the sign-up page", meetings.invite_url(fractal))
    if result.created:
        # signup_telegram already sent the confirmation (with the personal link as a button)
        return StartReply(None)
    return StartReply(
        f"You are already signed up for \"{fractal.name}\". Your personal page shows the countdown and, "
        "in the last hour before the start, the check-in button.",
        "Open my page", meetings.personal_url(fractal, result.member), web_app=True)
