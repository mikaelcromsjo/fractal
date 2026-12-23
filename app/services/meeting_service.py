# app/services/meeting_service.py
"""The meeting flow: set up a meeting, sign people up, remind, check in, sort.

Vocabulary: a meeting is a `Fractal` with `meta["meeting"] = True`. Its life:

    waiting --(T-checkin)--> checkin --(start)--> open --> closed    (existing statuses)
                                  \\--(too few confirmed)--> postponed --(host sets time)--> waiting
    waiting / checkin / postponed --(host)--> cancelled
    with an opening video: checkin --(start)--> opening --(minutes elapsed, or host "Start circles
                           now")--> open;  opening --(host)--> cancelled

People are `FractalMember` rows with a status: signed_up -> confirmed (checked in)
| declined | no_show (did not check in by the start). Only `confirmed` are sorted.

Time: everything is UTC; every function that depends on "now" takes `now=None`
(None = the real clock) so tests can run the whole schedule with a fake clock.

Entry points for the other layers:
  * routers/meetings_router.py   the JSON API (see its docstring for shapes)
  * services/fractal_service.check_fractals -> run_schedule(db, now)   the poller
  * telegram bot (Phase 2): signup_telegram(...)
Errors are MeetingError subclasses; the router maps them to HTTP status codes.
Nothing here logs tokens or email addresses.
"""
import logging
import traceback
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from uuid import uuid4

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from domain.slugs import generate_slug, looks_like_slug
from infrastructure.models import (
    Contact, Fractal, FractalMember, Group, GroupMember, HelpRequest, NotificationLog, Outbox, Round, User,
)
from repositories.fractal_repos import (
    add_group_member_repo, build_default_fractal_meta, get_all_rounds_for_fractal_repo,
    get_confirmed_fractal_members_repo, get_groups_for_round_repo, open_fractal_repo,
)
from services import embed, fractal_service, tokens, video as video_mod, video_wake
from services.messages import one_line
from services.notify import OPTOUT_KIND, normalize_email, notify

logger = logging.getLogger(__name__)

CHECKIN_GRACE = timedelta(minutes=5)  # check-in stays open this long after the start
DEFAULT_REMINDERS = [20160, 4320, 1440, 60]  # minutes before the start: 2 weeks, 3 days, 1 day, 1 hour
# Reminder offsets that have their own message. The 1-hour offset (60) is the
# check-in message itself (event checkin_open), which is always sent.
REMINDER_EVENTS = {20160: "reminder_2w", 4320: "reminder_3d", 1440: "reminder_1d"}
ALLOWED_REMINDERS = set(DEFAULT_REMINDERS)
PRE_START = ("waiting", "checkin")            # the poller starts these at their start time
POLLED = PRE_START + ("opening",)             # ... and ends the opening video of these
CAN_SIGN_UP = ("waiting", "checkin", "postponed")
CAN_CHANGE = ("waiting", "checkin", "postponed")  # host may start / postpone / cancel
CAN_CANCEL = CAN_CHANGE + ("opening",)            # cancelling is also possible while the opening runs
OPENING_DEFAULT_MINUTES = 10
OPENING_MAX_MINUTES = 120
STUCK_COOLDOWN = timedelta(minutes=5)         # one "I'm stuck" per person per 5 minutes
STUCK_MAILS_PER_HOUR = 6                      # the host's inbox is protected too; the host page lists all
KEEP_ON_RESCHEDULE = ("signup_confirm", "host_created")  # everything else is sent again for a new time
DEFAULT_MAX_PARTICIPANTS = 500                # sign-up stops here (a host may choose 2 to MAX_MAX_PARTICIPANTS)
MAX_MAX_PARTICIPANTS = 2000
CONFIRM_MAIL_INTERVAL = timedelta(hours=1)    # at most one "please confirm" mail per unverified address per hour
MEMBER_STATUSES = ("signed_up", "confirmed", "declined", "no_show")


# ---------------------------------------------------------------- errors

class MeetingError(Exception):
    """Base class. `code` is a short stable string the UI can switch on."""
    code = "error"

    def __init__(self, message: str = "", **extra):
        super().__init__(message or self.code)
        self.extra = extra


class NotFound(MeetingError):
    code = "not_found"


class Forbidden(MeetingError):
    code = "forbidden"


class Invalid(MeetingError):
    code = "invalid"


class Conflict(MeetingError):
    """The meeting is in the wrong state for this action."""
    code = "wrong_state"


class RateLimited(MeetingError):
    code = "rate_limited"


class MeetingFull(Conflict):
    """max_participants reached: nobody new can sign up."""
    code = "meeting_full"


class NotInCircle(Forbidden):
    """No call for this person: not checked in, not sorted yet, or not in a Circle."""
    code = "not_in_circle"


class VideoUnavailable(Conflict):
    """The meeting has no video for this round (off, or the round is after `video.rounds`)."""
    code = "video_unavailable"


class RoundOver(Conflict):
    code = "round_over"


class CheckinNotOpen(Conflict):
    code = "checkin_not_open"


class CheckinClosed(Conflict):
    code = "checkin_closed"


# ---------------------------------------------------------------- small helpers

def _now(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(timezone.utc)
    return now if now.tzinfo else now.replace(tzinfo=timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    dt = _aware(dt)
    return dt.astimezone(timezone.utc).isoformat() if dt else None


def format_utc(dt: datetime) -> str:
    """For messages: 'Saturday 10 January 2027, 18:00 UTC'."""
    dt = _aware(dt).astimezone(timezone.utc)
    return f"{dt:%A} {dt.day} {dt:%B %Y}, {dt:%H:%M} UTC"


# Characters that make text look different from what it is: invisible spacing, bidirectional overrides
# (they can reverse the order of what follows), line/paragraph separators. Zero-width joiner / non-joiner
# are kept: emoji sequences and several scripts need them.
_HIDDEN = set("\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b\u200e\u200f\u2028\u2029"
              "\u202a\u202b\u202c\u202d\u202e\u2060\u2061\u2062\u2063\u2064\u2066\u2067\u2068\u2069"
              "\u206a\u206b\u206c\u206d\u206e\u206f\u3164\ufeff\uffa0\ufff9\ufffa\ufffb")


def _clean_text(value, max_len: int, field: str, required: bool = False) -> str:
    """User text for a name, description or message: Unicode-normalised (NFC), no control characters
    (newline and tab stay), no invisible or direction-changing characters, trimmed."""
    text = unicodedata.normalize("NFC", str(value or ""))
    text = "".join(ch for ch in text if ch in "\n\t" or (
        ch not in _HIDDEN and unicodedata.category(ch) not in ("Cc", "Cs", "Co", "Cn")))
    text = text.strip()
    if required and not text:
        raise Invalid(f"{field} is required", field=field)
    if len(text) > max_len:
        raise Invalid(f"{field} is too long (max {max_len} characters)", field=field)
    return text


def is_meeting(fractal: Fractal) -> bool:
    return bool((fractal.meta or {}).get("meeting"))


def is_demo(fractal: Fractal) -> bool:
    """A demo meeting (services/demo_service.py): played by one visitor with made-up people, nothing is ever sent."""
    return bool((fractal.meta or {}).get("demo"))


def refuse_demo(fractal: Fractal) -> None:
    """The email / Telegram sign-up paths do not exist for a demo: the demo page signs people up with a name only."""
    if is_demo(fractal):
        raise Conflict("This is a demo: sign up with just your name on the demo page. Nothing is sent by email.",
                       status=fractal.status)


def meeting_config(fractal: Fractal) -> dict:
    """The meeting settings stored in fractal.meta, with defaults for missing keys."""
    meta = fractal.meta or {}
    return {
        "min_participants": int(meta.get("min_participants") or 4),
        "max_participants": int(meta.get("max_participants") or DEFAULT_MAX_PARTICIPANTS),
        "checkin_minutes": int(meta.get("checkin_minutes") or 60),
        "reminders": list(meta.get("reminders") if meta.get("reminders") is not None else DEFAULT_REMINDERS),
        "video": meta.get("video") or {"provider": "none", "rounds": "all", "link": None},
        "opening": {"url": None, "minutes": 0, "kind": "recorded", "started_at": None, **(meta.get("opening") or {})},
        "round_time": int(meta.get("round_time") or settings.ROUND_TIME_DEFAULT),
        "group_size": int(meta.get("group_size") or settings.GROUP_SIZE_DEFAULT),
    }


def meeting_defaults() -> dict:
    """What a new meeting gets when the host does not choose (shown on the host form)."""
    return {"group_size": settings.GROUP_SIZE_DEFAULT, "round_time": settings.ROUND_TIME_DEFAULT,
            "min_participants": 4, "reminders": list(DEFAULT_REMINDERS), "opening_minutes": OPENING_DEFAULT_MINUTES}


def checkin_opens_at(fractal: Fractal) -> datetime:
    return _aware(fractal.start_date) - timedelta(minutes=meeting_config(fractal)["checkin_minutes"])


def checkin_closes_at(fractal: Fractal) -> datetime:
    return _aware(fractal.start_date) + CHECKIN_GRACE


# ---------------------------------------------------------------- the opening video

def has_opening(fractal: Fractal) -> bool:
    """True when the meeting has an opening whose address is (still) an acceptable video."""
    url = meeting_config(fractal)["opening"].get("url")
    return bool(url) and embed.safe_embed(url) is not None


def _parse_iso(value) -> Optional[datetime]:
    try:
        return _aware(datetime.fromisoformat(value)) if value else None
    except (TypeError, ValueError):
        return None


def opening_started_at(fractal: Fractal) -> Optional[datetime]:
    return _parse_iso(meeting_config(fractal)["opening"].get("started_at"))


def opening_ends_at(fractal: Fractal) -> Optional[datetime]:
    started = opening_started_at(fractal)
    minutes = int(meeting_config(fractal)["opening"].get("minutes") or 0)
    return started + timedelta(minutes=minutes) if started else None


def _set_opening_started(fractal: Fractal, started_at: Optional[datetime]) -> None:
    """Remember when the opening began (None = forget). `meta` is a plain JSON column, so it is replaced, not changed in place."""
    meta = dict(fractal.meta or {})
    opening = dict(meta.get("opening") or {})
    opening["started_at"] = _iso(started_at) if started_at else None
    meta["opening"] = opening
    fractal.meta = meta


def opening_view(fractal: Fractal, now: datetime, include_embed: bool) -> Optional[dict]:
    """The opening as the personal/host pages need it, or None when the meeting has none.
    `embed` (only with include_embed) holds the iframe address with the start offset for `now`."""
    cfg = meeting_config(fractal)["opening"]
    if not cfg.get("url"):
        return None
    started, ends = opening_started_at(fractal), opening_ends_at(fractal)
    view = {
        "kind": cfg.get("kind") or "recorded",
        "minutes": int(cfg.get("minutes") or 0),
        "started_at": _iso(started),
        "ends_at": _iso(ends),
        "active": fractal.status == "opening",
        "embed": None,
    }
    if include_embed and started is not None:
        view["embed"] = embed.safe_embed(cfg["url"], view["kind"], (now - started).total_seconds())
    return view


# ---------------------------------------------------------------- links

def _base() -> str:
    return settings.public_base_url.rstrip("/")


def invite_url(fractal: Fractal) -> str:
    return f"{_base()}/m/{fractal.slug}"


def ics_url(fractal: Fractal) -> str:
    return f"{_base()}/api/v1/meetings/{fractal.slug}/event.ics"


def host_url(fractal: Fractal) -> str:
    return f"{_base()}/m/{fractal.slug}/host/{tokens.host_token(fractal.id)}"


def personal_path(fractal: Fractal, member: FractalMember) -> str:
    return f"/m/{fractal.slug}/me/{tokens.member_token(member.id)}"


def personal_url(fractal: Fractal, member: FractalMember) -> str:
    return _base() + personal_path(fractal, member)


def verify_url(fractal: Fractal, contact: Contact) -> str:
    """Link in the confirmation email: a friendly web page ("You are in") that links to
    the personal page. The JSON endpoint /api/v1/meetings/verify/<token>?slug= still works."""
    return f"{_base()}/m/{fractal.slug}/verify/{tokens.verify_token(contact.id, contact.address)}"


def telegram_url(fractal: Fractal) -> str:
    return f"https://t.me/{settings.bot_username}?start=fractal_{fractal.slug}"


def message_ctx(fractal: Fractal) -> dict:
    """Template values shared by every message of a meeting (no per-person links)."""
    cfg = meeting_config(fractal)
    return {
        "slug": fractal.slug,
        "name": fractal.name,
        "description": (fractal.description or "")[:500],
        "start_utc": format_utc(fractal.start_date),
        "invite_url": invite_url(fractal),
        "ics_url": ics_url(fractal),
        "checkin_minutes": cfg["checkin_minutes"],
        "checkin_closes_utc": format_utc(checkin_closes_at(fractal)),
        "min_participants": cfg["min_participants"],
    }


# ---------------------------------------------------------------- lookups

async def get_by_slug(db: AsyncSession, slug: str) -> Fractal:
    if not looks_like_slug(slug):
        raise NotFound("meeting not found")
    fractal = (await db.execute(select(Fractal).where(Fractal.slug == slug))).scalars().first()
    if fractal is None or not is_meeting(fractal):
        raise NotFound("meeting not found")
    return fractal


async def members_of(db: AsyncSession, fractal_id: int, status: Optional[str] = None) -> List[FractalMember]:
    query = select(FractalMember).where(FractalMember.fractal_id == fractal_id, FractalMember.left_at.is_(None))
    if status:
        query = query.where(FractalMember.status == status)
    # populate_existing: bulk UPDATEs (reschedule, no_show) must show up in rows already loaded
    query = query.order_by(FractalMember.id).execution_options(populate_existing=True)
    return list((await db.execute(query)).scalars().all())


def require_host(fractal: Fractal, token: str) -> None:
    if not tokens.check_host_token(fractal.id, token):
        raise Forbidden("invalid host link")


async def member_by_token(db: AsyncSession, fractal: Fractal, token: str) -> FractalMember:
    """The attendee a personal link belongs to. Tokens are not stored, so this
    recomputes the token of each member of the meeting and compares in constant time."""
    found = None
    for member in await members_of(db, fractal.id):
        if tokens.check_member_token(member.id, token):
            found = member  # no early exit: same work whether or not it matches
    if found is None:
        raise Forbidden("invalid personal link")
    return found


# ---------------------------------------------------------------- create

@dataclass
class CreatedMeeting:
    fractal: Fractal
    invite_url: str
    host_url: str
    ics_url: str


def _validate_video(video) -> dict:
    """{provider, rounds, link}. `jitsi` is refused (422) when this server has no Jitsi settings, `link` needs an
    https address. Messages are sentences for the host."""
    video = dict(video or {})
    provider = video.get("provider") or "none"
    if provider not in ("none", "jitsi", "link"):
        raise Invalid("video provider must be none, jitsi or link", field="video")
    if provider == "jitsi" and not video_mod.jitsi_configured():
        raise Invalid("Our own video rooms are not switched on on this server. Choose your own call link, or no video.",
                      field="video")
    rounds = video.get("rounds", "all")
    if rounds != "all":
        if isinstance(rounds, bool) or not isinstance(rounds, int) or not 1 <= rounds <= 50:
            raise Invalid('Video can be in all rounds, or in the first 1 to 50 rounds.', field="video_rounds")
    try:
        link = video_mod.validate_link(video.get("link"))
    except video_mod.LinkError as exc:
        raise Invalid(str(exc), field="video_link") from None
    if provider == "link" and not link:
        raise Invalid("Please paste the address of your video call (it starts with https://).", field="video_link")
    return {"provider": provider, "rounds": rounds, "link": link}


def _validate_opening(opening) -> dict:
    """{url, minutes, kind}. With an address: it must be a YouTube/Vimeo video (see services/embed.py),
    minutes 1-120 (default 10), kind "recorded" (default) or "live". Without one: no opening."""
    opening = dict(opening or {})
    url = opening.get("url")
    minutes = opening.get("minutes")
    if minutes is not None and (isinstance(minutes, bool) or not isinstance(minutes, int)
                                or not 0 <= minutes <= OPENING_MAX_MINUTES):
        raise Invalid(f"The opening can run from 1 to {OPENING_MAX_MINUTES} minutes.", field="opening_minutes")
    if url is None or str(url).strip() == "":
        return {"url": None, "minutes": 0, "kind": "recorded", "started_at": None}
    try:
        embed.parse_video_url(url)
    except embed.EmbedError as exc:
        raise Invalid(str(exc), field="opening") from None
    if minutes is None:
        minutes = OPENING_DEFAULT_MINUTES
    if minutes < 1:
        raise Invalid(f"The opening can run from 1 to {OPENING_MAX_MINUTES} minutes.", field="opening_minutes")
    kind = opening.get("kind") or "recorded"
    if kind not in embed.KINDS:
        raise Invalid("Please say whether the opening is a recorded video or a live stream.", field="opening")
    return {"url": str(url).strip(), "minutes": minutes, "kind": kind, "started_at": None}


def _validate_url(value, field: str) -> Optional[str]:
    if value in (None, ""):
        return None
    value = str(value).strip()
    if len(value) > 500 or not value.lower().startswith(("https://", "http://")) or any(c.isspace() for c in value):
        raise Invalid(f"{field} must be a web address starting with https://", field=field)
    return value


async def _user_for_email(db: AsyncSession, email: str, name: Optional[str], now: datetime) -> Tuple[User, Contact]:
    """The person behind an email address: reuse the existing contact, else create
    a User (telegram_id "email-<uuid>") and an unverified email Contact."""
    contact = (await db.execute(
        select(Contact).where(Contact.kind == "email", Contact.address == email).order_by(Contact.id).limit(1)
    )).scalars().first()
    if contact is not None:
        user = await db.get(User, contact.user_id)
        if name and not (user.username or "").strip():
            user.username = name
            await db.commit()
        return user, contact
    user = User(username=name or None, telegram_id=f"email-{uuid4()}")
    db.add(user)
    await db.flush()
    contact = Contact(user_id=user.id, kind="email", address=email)
    db.add(contact)
    await db.commit()
    return user, contact


async def create_meeting(
    db: AsyncSession,
    *,
    name: str,
    start_at: datetime,
    description: str = "",
    round_time: Optional[int] = None,
    group_size: Optional[int] = None,
    reminders: Optional[List[int]] = None,
    min_participants: int = 4,
    max_participants: int = DEFAULT_MAX_PARTICIPANTS,
    checkin_minutes: int = 60,
    video: Optional[dict] = None,
    opening: Optional[dict] = None,
    host_email: Optional[str] = None,
    host_name: Optional[str] = None,
    host_user_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> CreatedMeeting:
    """Create a meeting. start_at must be timezone-aware. round_time is in minutes
    (any length from 1 minute to 30 days). Emails the host their links when host_email is given."""
    now = _now(now)
    name = _clean_text(name, 120, "name", required=True)
    description = _clean_text(description, 2000, "description")
    if start_at.tzinfo is None:
        raise Invalid("start_at needs a timezone (use ISO-8601 with an offset, e.g. 2027-01-10T18:00:00+01:00)", field="start_at")
    start_at = start_at.astimezone(timezone.utc)
    if start_at <= now + timedelta(minutes=5):
        raise Invalid("start_at must be at least 5 minutes from now", field="start_at")
    if start_at > now + timedelta(days=366):
        raise Invalid("start_at is more than a year away", field="start_at")

    defaults = build_default_fractal_meta()
    round_time = defaults["round_time"] if round_time is None else round_time
    group_size = defaults["group_size"] if group_size is None else group_size
    if not 1 <= int(round_time) <= 43200:
        raise Invalid("round_time must be 1 to 43200 minutes", field="round_time")
    if not 2 <= int(group_size) <= 50:
        raise Invalid("group_size must be 2 to 50", field="group_size")
    if not 1 <= int(min_participants) <= 1000:
        raise Invalid("min_participants must be 1 to 1000", field="min_participants")
    if not 2 <= int(max_participants) <= MAX_MAX_PARTICIPANTS:
        raise Invalid(f"max_participants must be 2 to {MAX_MAX_PARTICIPANTS}", field="max_participants")
    if int(min_participants) > int(max_participants):
        raise Invalid("min_participants cannot be more than max_participants", field="min_participants")
    if not 5 <= int(checkin_minutes) <= 1440:
        raise Invalid("checkin_minutes must be 5 to 1440", field="checkin_minutes")
    reminders = DEFAULT_REMINDERS if reminders is None else sorted(set(reminders), reverse=True)
    if any(r not in ALLOWED_REMINDERS for r in reminders):
        raise Invalid("reminders can be 20160, 4320, 1440 and 60 (minutes before the start)", field="reminders")

    host_address = None
    if host_email:
        host_address = normalize_email(host_email)
        if not host_address:
            raise Invalid("host_email is not a valid email address", field="host_email")
    meta = {
        **defaults,
        "meeting": True,
        "round_time": int(round_time),
        "group_size": int(group_size),
        "min_participants": int(min_participants),
        "max_participants": int(max_participants),
        "checkin_minutes": int(checkin_minutes),
        "reminders": list(reminders),
        "video": _validate_video(video),
        "opening": _validate_opening(opening),
    }

    host_contact = None
    if host_address:
        host_user, host_contact = await _user_for_email(db, host_address, _clean_text(host_name, 80, "host_name") or None, now)
        host_user_id = host_user.id

    fractal = None
    for _ in range(5):  # a slug collision is astronomically unlikely, but retrying is cheap
        fractal = Fractal(name=name, description=description, start_date=start_at, status="waiting",
                          meta=meta, slug=generate_slug(), host_user_id=host_user_id)
        db.add(fractal)
        try:
            await db.commit()
            break
        except IntegrityError:
            await db.rollback()
            fractal = None
    if fractal is None:
        raise MeetingError("could not allocate a meeting id, try again")
    await db.refresh(fractal)

    if host_user_id:
        # The address was typed by whoever filled in the form: it may be a third party's. One mail an hour to an unverified one.
        if host_contact is None or await may_send_confirmation(db, host_contact, now):
            await resume_emails(db, fractal.id, host_user_id)
            await notify(db, [host_user_id], "host_created",
                         {**message_ctx(fractal), "host_url": host_url(fractal)}, fractal_id=fractal.id)
    return CreatedMeeting(fractal, invite_url(fractal), host_url(fractal), ics_url(fractal))


# ---------------------------------------------------------------- signup

@dataclass
class SignupResult:
    member: FractalMember
    user: User
    created: bool  # False = this person was already signed up


async def _check_room(db: AsyncSession, fractal: Fractal) -> None:
    """Refuse a new sign-up when the meeting is full (a script cannot fill the meeting with thousands of fake people)."""
    cap = meeting_config(fractal)["max_participants"]
    count = (await db.execute(select(func.count()).select_from(FractalMember).where(
        FractalMember.fractal_id == fractal.id, FractalMember.left_at.is_(None)))).scalar_one()
    if count >= cap:
        raise MeetingFull(f"this meeting is full ({cap} people have signed up)", max_participants=cap)


async def may_send_confirmation(db: AsyncSession, contact: Contact, now: datetime) -> bool:
    """One "please confirm" mail per unverified address per hour, so the sign-up form cannot be used to
    flood a stranger's inbox. Verified addresses (the owner has proven it is theirs) are not limited here
    (the per-IP limits still apply). Atomic: two requests at once cannot both pass."""
    if contact.verified_at is not None:
        return True
    window_start = now - CONFIRM_MAIL_INTERVAL
    result = await db.execute(
        update(Contact).where(
            Contact.id == contact.id,
            or_(Contact.confirm_mail_at.is_(None), Contact.confirm_mail_at <= window_start, Contact.confirm_mail_at > now),
        ).values(confirm_mail_at=now))
    await db.commit()
    return result.rowcount == 1


async def _sign_up_user(db: AsyncSession, fractal: Fractal, user: User, now: datetime) -> Tuple[FractalMember, bool]:
    if fractal.status not in CAN_SIGN_UP:
        raise Conflict("this meeting is not open for sign-up", status=fractal.status)
    existing = (await db.execute(
        select(FractalMember).where(FractalMember.fractal_id == fractal.id, FractalMember.user_id == user.id)
        .order_by(FractalMember.id).limit(1)
    )).scalars().first()
    if existing is not None:
        if existing.left_at is not None:  # came back
            await _check_room(db, fractal)
            existing.left_at = None
            existing.status = "signed_up"
            existing.joined_at = now
            await db.commit()
        return existing, False
    await _check_room(db, fractal)
    member = FractalMember(fractal_id=fractal.id, user_id=user.id, status="signed_up", joined_at=now)
    db.add(member)
    await db.commit()
    await db.refresh(member)
    return member, True


async def signup_email(db: AsyncSession, fractal: Fractal, email: str, name: Optional[str] = None,
                       now: Optional[datetime] = None, resend: bool = True) -> SignupResult:
    """Sign up by email: creates the person if new and sends the confirmation mail
    (verify link + personal link). Signing up again re-sends it when `resend`
    (the router rate-limits that), so a lost mail can be recovered."""
    now = _now(now)
    refuse_demo(fractal)
    address = normalize_email(email)
    if not address:
        raise Invalid("please enter a valid email address", field="email")
    name = _clean_text(name, 80, "name") or None
    user, contact = await _user_for_email(db, address, name, now)
    member, created = await _sign_up_user(db, fractal, user, now)
    if (created or resend) and await may_send_confirmation(db, contact, now):
        extra = {"personal_url": personal_url(fractal, member)}
        if contact.verified_at is None:
            extra["verify_url"] = verify_url(fractal, contact)
        await resume_emails(db, fractal.id, user.id)   # signing up again is an explicit "yes, mail me"
        await notify(db, [user.id], "signup_confirm", message_ctx(fractal), fractal_id=fractal.id,
                     per_user={user.id: extra}, dedupe=False)
    return SignupResult(member, user, created)


async def signup_telegram(db: AsyncSession, fractal: Fractal, telegram_id: str, name: Optional[str] = None,
                          now: Optional[datetime] = None) -> SignupResult:
    """Sign up a Telegram user (called by the bot's deep link). Adds a verified
    Contact(kind="telegram") and sends the confirmation with the personal link."""
    now = _now(now)
    refuse_demo(fractal)
    telegram_id = str(telegram_id).strip()
    if not telegram_id.isdigit():
        raise Invalid("telegram_id must be a number", field="telegram_id")
    name = _clean_text(name, 80, "name") or None
    user = (await db.execute(select(User).where(User.telegram_id == telegram_id).limit(1))).scalars().first()
    if user is None:
        user = User(username=name, telegram_id=telegram_id)
        db.add(user)
        await db.commit()
        await db.refresh(user)
    has_contact = (await db.execute(select(Contact.id).where(
        Contact.user_id == user.id, Contact.kind == "telegram", Contact.address == telegram_id))).first()
    if has_contact is None:
        db.add(Contact(user_id=user.id, kind="telegram", address=telegram_id, verified_at=now))
        await db.commit()
    member, created = await _sign_up_user(db, fractal, user, now)
    if created:
        await notify(db, [user.id], "signup_confirm", message_ctx(fractal), fractal_id=fractal.id,
                     per_user={user.id: {"personal_url": personal_url(fractal, member)}})
    return SignupResult(member, user, created)


@dataclass
class Verified:
    contact: Contact
    member_path: Optional[str]  # personal page path when ?slug= named a meeting this person joined


async def verify_contact(db: AsyncSession, token: str, slug: Optional[str] = None,
                         now: Optional[datetime] = None) -> Verified:
    """Double opt-in: the link in the confirmation email marks the address verified.
    Safe to open twice."""
    contact_id = tokens.parse_verify_token(token)
    contact = await db.get(Contact, contact_id) if contact_id else None
    if contact is None or not tokens.check_verify_token(contact.id, contact.address, token):
        raise Forbidden("invalid or expired link")
    if contact.verified_at is None:
        contact.verified_at = _now(now)
        await db.commit()
    path = None
    if slug and looks_like_slug(slug):
        fractal = (await db.execute(select(Fractal).where(Fractal.slug == slug))).scalars().first()
        if fractal is not None:
            member = (await db.execute(select(FractalMember).where(
                FractalMember.fractal_id == fractal.id, FractalMember.user_id == contact.user_id,
                FractalMember.left_at.is_(None)).limit(1))).scalars().first()
            path = personal_path(fractal, member) if member else None
    return Verified(contact, path)


# ---------------------------------------------------------------- email on the personal page

async def auto_verify(db: AsyncSession, member: FractalMember, now: Optional[datetime] = None) -> bool:
    """Opening the personal link proves the person reads the inbox it was mailed to, so
    their email address counts as verified (no second click needed). Only for people
    who signed up by email (User.telegram_id "email-..."): a Telegram person's link
    came by Telegram, which says nothing about an address they added later.
    Returns True if something was marked verified. Safe to repeat."""
    user = await db.get(User, member.user_id)
    if user is None or not str(user.telegram_id or "").startswith("email-"):
        return False
    contacts = (await db.execute(select(Contact).where(
        Contact.user_id == user.id, Contact.kind == "email", Contact.verified_at.is_(None)))).scalars().all()
    if not contacts:
        return False
    when = _now(now)
    for contact in contacts:
        contact.verified_at = when
    await db.commit()
    return True


async def add_email(db: AsyncSession, fractal: Fractal, member: FractalMember, email: str,
                    now: Optional[datetime] = None) -> bool:
    """A person (usually from Telegram) adds an email address on their personal page.
    The address starts unverified and gets a mail with a verify link; reminders by
    email start once they click it. The answer never says whether the address is
    already known to someone else: if it is, nothing is attached and False is
    returned (the page still says "we sent a mail", like signup does).
    Returns True when a confirmation mail was sent."""
    now = _now(now)
    refuse_demo(fractal)
    address = normalize_email(email)
    if not address:
        raise Invalid("please enter a valid email address", field="email")
    user = await db.get(User, member.user_id)
    existing = (await db.execute(select(Contact).where(Contact.kind == "email", Contact.address == address)
                                 .order_by(Contact.id).limit(1))).scalars().first()
    if existing is not None and existing.user_id != user.id:
        return False
    if existing is None:
        existing = Contact(user_id=user.id, kind="email", address=address)
        db.add(existing)
        await db.commit()
        await db.refresh(existing)
    if existing.verified_at is not None:
        return False
    if not await may_send_confirmation(db, existing, now):
        return False
    await resume_emails(db, fractal.id, user.id)
    # Email channel only: a verify link sent over Telegram would prove nothing about the inbox.
    from services import notify as notify_module
    await notify(db, [user.id], "email_added", message_ctx(fractal), fractal_id=fractal.id, dedupe=False,
                 adapters=[a for a in notify_module.ADAPTERS if a.channel == "email"],
                 per_user={user.id: {"verify_url": verify_url(fractal, existing),
                                     "personal_url": personal_url(fractal, member)}})
    return True


# ---------------------------------------------------------------- "stop emails for this meeting"

def stop_url(fractal: Fractal, user_id: int) -> str:
    return f"{_base()}/m/{fractal.slug}/stop/{tokens.stop_token(fractal.id, user_id)}"


def stop_path(fractal: Fractal, user_id: int) -> str:
    return f"/m/{fractal.slug}/stop/{tokens.stop_token(fractal.id, user_id)}"


async def user_for_stop_token(db: AsyncSession, fractal: Fractal, token: str) -> int:
    """The user a stop link belongs to (constant-time signature check). Forbidden when it is not valid."""
    user_id = tokens.parse_stop_token(token)
    if user_id is None or not tokens.check_stop_token(fractal.id, user_id, token):
        raise Forbidden("invalid link")
    return user_id


async def emails_stopped(db: AsyncSession, fractal_id: int, user_id: int) -> bool:
    row = (await db.execute(select(NotificationLog.id).where(
        NotificationLog.fractal_id == fractal_id, NotificationLog.user_id == user_id,
        NotificationLog.kind == OPTOUT_KIND, NotificationLog.channel == "email").limit(1))).first()
    return row is not None


async def stop_emails(db: AsyncSession, fractal: Fractal, user_id: int) -> None:
    """No more email from this meeting to this person (Telegram and the web page are not affected).
    Stored as a notification_log row, so the notifier needs no other lookup. Safe to repeat."""
    await db.execute(pg_insert(NotificationLog).values(
        fractal_id=fractal.id, user_id=user_id, kind=OPTOUT_KIND, channel="email"
    ).on_conflict_do_nothing(constraint="uq_notification_once"))
    await db.commit()


async def resume_emails(db: AsyncSession, fractal_id: int, user_id: int) -> None:
    await db.execute(delete(NotificationLog).where(
        NotificationLog.fractal_id == fractal_id, NotificationLog.user_id == user_id,
        NotificationLog.kind == OPTOUT_KIND, NotificationLog.channel == "email"))
    await db.commit()


# ---------------------------------------------------------------- forgetting a person

async def forget_email(db: AsyncSession, email: str, commit: bool = True) -> dict:
    """Remove a person who asked to be forgotten, found by email address (used by scripts/forget_email.py).

    Deleted: their contacts (email, telegram), their outbox rows, their notification_log and help_requests
    rows. Anonymised: the user row (name -> "Deleted person", telegram_id -> "deleted-<id>", prefs emptied) and
    their membership rows are marked left, so Circles and rounds that already happened keep their shape (a
    proposal they wrote stays, under the name "Deleted person"). Returns counts. Safe to repeat (second run: zeros).
    commit=False leaves the transaction open so a dry run can roll it back.
    """
    address = normalize_email(email)
    if not address:
        raise Invalid("please enter a valid email address", field="email")
    user_ids = [uid for uid, in (await db.execute(
        select(Contact.user_id).where(Contact.kind == "email", Contact.address == address))).all()]
    counts = {"users": 0, "contacts": 0, "outbox": 0, "notification_log": 0, "help_requests": 0, "memberships": 0}
    outbox_deleted = await db.execute(delete(Outbox).where(func.lower(Outbox.to_address) == address))
    counts["outbox"] = outbox_deleted.rowcount or 0
    for user_id in dict.fromkeys(user_ids):
        user = await db.get(User, user_id)
        if user is None:
            continue
        counts["notification_log"] += (await db.execute(delete(NotificationLog).where(NotificationLog.user_id == user_id))).rowcount or 0
        counts["help_requests"] += (await db.execute(delete(HelpRequest).where(HelpRequest.user_id == user_id))).rowcount or 0
        counts["contacts"] += (await db.execute(delete(Contact).where(Contact.user_id == user_id))).rowcount or 0
        counts["memberships"] += (await db.execute(update(FractalMember).where(
            FractalMember.user_id == user_id, FractalMember.left_at.is_(None)
        ).values(left_at=func.now()))).rowcount or 0
        user.username = "Deleted person"
        user.telegram_id = f"deleted-{user_id}"
        user.other_id = None
        user.prefs = {}
        user.active_fractal_id = None
        counts["users"] += 1
    if commit:
        await db.commit()
    else:
        await db.flush()   # the caller looks at the counts and rolls back (dry run)
    return counts


# ---------------------------------------------------------------- check-in

async def check_in(db: AsyncSession, fractal: Fractal, member: FractalMember, action: str,
                   now: Optional[datetime] = None) -> FractalMember:
    """action "confirm" ("I am coming") or "decline" ("I cannot make it").
    Allowed from checkin_opens_at up to start + 5 minutes (inclusive). Someone who
    confirms after the meeting has started is added to the smallest Circle of the
    first round."""
    now = _now(now)
    if action not in ("confirm", "decline"):
        raise Invalid("action must be confirm or decline", field="action")
    if fractal.status == "postponed":
        raise Conflict("this meeting is postponed; the host will set a new time", status="postponed")
    if fractal.status in ("cancelled", "closed"):
        raise Conflict("this meeting is over", status=fractal.status)
    opens, closes = checkin_opens_at(fractal), checkin_closes_at(fractal)
    if now < opens:
        raise CheckinNotOpen("check-in is not open yet", opens_at=_iso(opens))
    if now > closes:
        raise CheckinClosed("check-in is closed", closed_at=_iso(closes))

    started = fractal.status == "open"
    if action == "decline":
        if started and await _group_of_user(db, fractal.id, member.user_id) is not None:
            raise Conflict("the meeting has already started", status=fractal.status)
        member.status, member.confirmed_at = "declined", None
        await db.commit()
        return member

    if member.status != "confirmed":
        member.status, member.confirmed_at = "confirmed", now
        await db.commit()
    if started and await _group_of_user(db, fractal.id, member.user_id) is None:
        await _place_late_member(db, fractal, member, now)
    return member


async def _group_of_user(db: AsyncSession, fractal_id: int, user_id: int) -> Optional[Group]:
    """The user's Circle in the most recent round they are part of."""
    row = (await db.execute(
        select(Group).join(GroupMember, GroupMember.group_id == Group.id)
        .where(Group.fractal_id == fractal_id, GroupMember.user_id == user_id, GroupMember.left_at.is_(None))
        .order_by(Group.level.desc(), Group.id.desc()).limit(1)
    )).scalars().first()
    return row


async def _place_late_member(db: AsyncSession, fractal: Fractal, member: FractalMember, now: datetime) -> None:
    rounds = await get_all_rounds_for_fractal_repo(db, fractal.id)
    first = rounds[0] if rounds else None
    if first is None or first.status != "open":
        raise CheckinClosed("the first round is already over")
    groups = await get_groups_for_round_repo(db, first.id)
    if not groups:
        raise CheckinClosed("there is no Circle to join")
    sizes = {g.id: 0 for g in groups}
    counts = await db.execute(
        select(GroupMember.group_id, func.count()).where(
            GroupMember.group_id.in_(list(sizes)), GroupMember.left_at.is_(None)).group_by(GroupMember.group_id))
    for group_id, n in counts.all():
        sizes[group_id] = n
    smallest = min(groups, key=lambda g: (sizes[g.id], g.id))
    await add_group_member_repo(db, smallest.id, member.user_id)
    await _send_started(db, fractal, [member.user_id], now)


# ---------------------------------------------------------------- views (JSON-ready dicts)

def _first_name(user: User) -> str:
    parts = (user.username or "").split()
    return parts[0][:40] if parts else "Guest"


async def public_view(db: AsyncSession, fractal: Fractal) -> dict:
    """What anyone with the invite link may see. No tokens, no emails, no names."""
    cfg = meeting_config(fractal)
    count = (await db.execute(select(func.count()).select_from(FractalMember).where(
        FractalMember.fractal_id == fractal.id, FractalMember.left_at.is_(None)))).scalar_one()
    return {
        "slug": fractal.slug,
        "name": fractal.name,
        "description": fractal.description or "",
        "status": fractal.status,
        "start_at": _iso(fractal.start_date),
        "checkin_opens_at": _iso(checkin_opens_at(fractal)),
        "checkin_closes_at": _iso(checkin_closes_at(fractal)),
        "round_time_minutes": cfg["round_time"],
        "group_size": cfg["group_size"],
        "signup_open": fractal.status in CAN_SIGN_UP,
        "signed_up_count": count,
        "video": {"enabled": video_mod.effective(cfg["video"])[0] != "none"},
        "opening": {"enabled": bool(cfg["opening"].get("url"))},
        "invite_url": invite_url(fractal),
        "ics_url": ics_url(fractal),
        "telegram_url": telegram_url(fractal),
    }


async def _circle_info(db: AsyncSession, fractal: Fractal, user_id: int) -> Optional[dict]:
    group = await _group_of_user(db, fractal.id, user_id)
    if group is None:
        return None
    rnd = await db.get(Round, group.round_id)
    siblings = await get_groups_for_round_repo(db, group.round_id)
    number = sorted(g.id for g in siblings).index(group.id) + 1
    rows = (await db.execute(select(User).join(GroupMember, GroupMember.user_id == User.id).where(
        GroupMember.group_id == group.id, GroupMember.left_at.is_(None), User.id != user_id)
        .order_by(User.id))).scalars().all()
    ends = _aware(rnd.started_at) + timedelta(minutes=meeting_config(fractal)["round_time"]) if rnd and rnd.started_at else None
    return {
        "round_level": group.level,
        "group_id": group.id,
        "circle_number": number,
        "circle_count": len(siblings),
        "others": [_first_name(u) for u in rows],
        "round_ends_at": _iso(ends),
    }


def _circle_ctx(fractal: Fractal, circle: dict, user: User) -> video_mod.CircleCtx:
    return video_mod.CircleCtx(
        fractal_id=fractal.id, level=int(circle["round_level"] or 0), group_id=circle["group_id"],
        round_ends_at=_parse_iso(circle["round_ends_at"]), first_name=_first_name(user),
        link=video_mod.safe_link(meeting_config(fractal)["video"].get("link")))


def _video_on(fractal: Fractal, circle: Optional[dict], now: datetime) -> bool:
    """Does this Circle have a call right now? (Meeting running, video on for this round, round not long over.)"""
    if circle is None or fractal.status != "open":
        return False
    ends = _parse_iso(circle["round_ends_at"])
    if ends is not None and ends + video_mod.TOKEN_GRACE <= now:
        return False
    return video_mod.applies(meeting_config(fractal)["video"], int(circle["round_level"] or 0))


async def _video_block(fractal: Fractal, circle: Optional[dict], user: User, now: datetime) -> dict:
    """The `video` part of member_view (never a token; see video.view_block)."""
    cfg = meeting_config(fractal)["video"]
    on = _video_on(fractal, circle, now)
    level = int(circle["round_level"] or 0) if circle else None
    room = is_ready = None
    if on and video_mod.effective(cfg)[0] == "jitsi":
        room = video_mod.room_name(fractal.id, level, circle["group_id"])
        is_ready = await video_mod.ready()
    return video_mod.view_block(cfg, level, in_circle=on, room=room, is_ready=is_ready)


async def video_join(db: AsyncSession, fractal: Fractal, member: FractalMember,
                     now: Optional[datetime] = None) -> dict:
    """The person with this personal link presses "Join your Circle's call". Returns what the page needs to open it.

    Who may get a call (anything else is refused, and no token is made):
      * the meeting is running (status `open`) and the person is `confirmed`;
      * the person is really in a Circle of THIS meeting (their own Circle, the most recent round they are in);
      * video is on for that Circle's round (`video.rounds`) and the round did not end more than 15 minutes ago.
    The room and the token are made here, for that Circle and that person only: a person cannot ask for
    another Circle's room. With Jitsi not answering yet the answer has `ready: false` and no token.
    """
    now = _now(now)
    if member.status != "confirmed" or fractal.status != "open":
        raise NotInCircle("you are not in a Circle of this meeting (yet)")
    circle = await _circle_info(db, fractal, member.user_id)
    if circle is None:
        raise NotInCircle("you are not in a Circle of this meeting (yet)")
    cfg = meeting_config(fractal)["video"]
    ctx = _circle_ctx(fractal, circle, await db.get(User, member.user_id))
    if ctx.round_ends_at is not None and not video_mod.token_still_useful(ctx, now):
        raise RoundOver("this round is over, so its call is closed")
    if not video_mod.applies(cfg, ctx.level):
        raise VideoUnavailable("there is no video call for this round")
    provider, link = video_mod.effective(cfg)
    if provider == "jitsi" and not await video_mod.ready():
        return {"ok": True, "ready": False, "provider": "jitsi", "link": link, "help": video_mod.CAMERA_HELP}
    call = video_mod.room_for(cfg, ctx, now)
    return {"ok": True, "ready": True, "provider": call["provider"], "room": call["room"], "domain": call["domain"],
            "jwt": call["jwt"], "join_url": call["url"], "link": link,
            "help": video_mod.CAMERA_HELP if provider == "jitsi" else video_mod.LINK_HELP}


async def member_view(db: AsyncSession, fractal: Fractal, member: FractalMember,
                      now: Optional[datetime] = None) -> dict:
    """State for one person's page (/me/<token>)."""
    now = _now(now)
    user = await db.get(User, member.user_id)
    opens, closes = checkin_opens_at(fractal), checkin_closes_at(fractal)
    in_window = opens <= now <= closes and fractal.status in ("waiting", "checkin", "opening", "open")
    circle = await _circle_info(db, fractal, member.user_id) if fractal.status in ("open", "closed") else None
    cfg = meeting_config(fractal)
    emails = (await db.execute(select(Contact).where(Contact.user_id == user.id, Contact.kind == "email"))).scalars().all()
    view = {
        "slug": fractal.slug,
        "name": fractal.name,
        "person": {
            "name": user.username or "",
            "status": member.status,
            "email_verified": any(c.verified_at for c in emails),
            "has_email": bool(emails),
        },
        "meeting": {
            "status": fractal.status,
            "start_at": _iso(fractal.start_date),
            "checkin_opens_at": _iso(opens),
            "checkin_closes_at": _iso(closes),
            "group_size": cfg["group_size"],
            "round_minutes": cfg["round_time"],
            "has_opening": has_opening(fractal),
            "video_provider": video_mod.effective(cfg["video"])[0],   # what really happens (jitsi falls back to link/none)
        },
        "opening": opening_view(fractal, now, include_embed=fractal.status == "opening" and member.status == "confirmed"),
        "checkin": {
            "open": in_window,
            "can_confirm": in_window and circle is None and (member.status != "confirmed" or fractal.status == "open"),
            "can_decline": in_window and circle is None and member.status != "declined",
        },
        "circle": circle,
        "video": await _video_block(fractal, circle, user, now),
        # lets Phase 2/3 open the existing dashboard as this person (web_id = localStorage "fractal_web_id")
        "dashboard": {"fractal_id": fractal.id, "web_id": user.telegram_id} if circle else None,
        "server_time": _iso(now),
        "invite_url": invite_url(fractal),
        "ics_url": ics_url(fractal),
    }
    view["ui_state"] = ui_state(view)
    view["ui_sig"] = ui_signature(view)
    return view


# Which single screen the personal page shows. The page is built from this and
# nothing else; the browser polls member_view and reloads the screen when ui_sig changes.
UI_STATES = ("cancelled", "postponed", "over", "started", "opening", "starting", "checkin", "waiting",
             "declined", "no_show", "before")


def ui_state(view: dict) -> str:
    """The personal page's screen for a member_view dict (pure).

    cancelled / postponed   the meeting itself
    over                    the meeting is finished (closed)
    started                 sorted into a Circle: show it and "Open my Circle"
    opening                 checked in, the opening video is running (Circles form when it ends)
    starting                checked in, meeting is open, Circle not ready yet
    checkin                 check-in is open and this person has not said yes: the big button
    waiting                 checked in, waiting for the start
    declined / no_show      said no / did not check in in time
    before                  signed up, check-in not open yet
    """
    meeting, person, checkin = view["meeting"], view["person"], view["checkin"]
    status = meeting["status"]
    if status == "cancelled":
        return "cancelled"
    if status == "postponed":
        return "postponed"
    if view.get("circle") and status == "open":
        return "started"
    if status == "closed":
        return "over"
    if person["status"] == "no_show":
        return "no_show"
    if status == "opening":
        if person["status"] == "confirmed":
            return "opening"
        if person["status"] == "declined":
            return "declined"
        return "checkin" if checkin["can_confirm"] else "no_show"   # check-in is still open for 5 minutes
    if status == "open":
        return "starting" if person["status"] == "confirmed" else ("declined" if person["status"] == "declined" else "no_show")
    if person["status"] == "declined":
        return "declined"
    if person["status"] == "confirmed":
        return "waiting"
    return "checkin" if checkin["can_confirm"] else "before"


def ui_signature(view: dict) -> str:
    """Changes whenever the personal page would look different in a way the person
    must see (screen, time, Circle, address). Not the clock: the countdown is in the browser."""
    circle = view.get("circle") or {}
    parts = [view["ui_state"] if "ui_state" in view else ui_state(view), view["meeting"]["start_at"],
             view["person"]["status"], str(view["person"]["has_email"]), str(view["checkin"]["can_confirm"]),
             str(view["checkin"]["can_decline"]), str(circle.get("group_id", "")), str(circle.get("round_level", ""))]
    return "|".join(parts)


async def _log_counts(db: AsyncSession, fractal_id: int) -> Dict[str, int]:
    rows = await db.execute(select(NotificationLog.kind, func.count()).where(
        NotificationLog.fractal_id == fractal_id).group_by(NotificationLog.kind))
    return {kind: n for kind, n in rows.all()}


def schedule_of(fractal: Fractal, now: datetime, sent: Dict[str, int]) -> List[dict]:
    """The planned messages and moments, for the host page."""
    cfg = meeting_config(fractal)
    start = _aware(fractal.start_date)
    items = []
    for k in sorted((r for r in cfg["reminders"] if r in REMINDER_EVENTS), reverse=True):
        at = start - timedelta(minutes=k)
        items.append({"event": REMINDER_EVENTS[k], "at": _iso(at), "due": now >= at, "sent": sent.get(REMINDER_EVENTS[k], 0)})
    items.append({"event": "checkin_open", "at": _iso(checkin_opens_at(fractal)),
                  "due": now >= checkin_opens_at(fractal), "sent": sent.get("checkin_open", 0)})
    items.append({"event": "started", "at": _iso(start), "due": now >= start, "sent": sent.get("started", 0)})
    return items


def _host_video(stored: dict) -> dict:
    """What the host page says about video: what was chosen and what really happens (they differ when Jitsi is not
    set up on this server any more: then the pasted link, or nothing, is used)."""
    provider, link = video_mod.effective(stored)
    return {"chosen": stored.get("provider") or "none", "provider": provider, "rounds": stored.get("rounds", "all"),
            "link": link, "link_host": (link or "").split("/")[2] if link else "",
            "fallback": (stored.get("provider") or "none") != provider}


async def host_view(db: AsyncSession, fractal: Fractal, now: Optional[datetime] = None) -> dict:
    """State for the host page. Includes email addresses: show only behind the host link."""
    now = _now(now)
    cfg = meeting_config(fractal)
    members = await members_of(db, fractal.id)
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_([m.user_id for m in members] or [0])))).scalars()}
    contacts: Dict[int, List[Contact]] = {}
    for c in (await db.execute(select(Contact).where(Contact.user_id.in_(list(users) or [0])))).scalars():
        contacts.setdefault(c.user_id, []).append(c)
    counts = {s: 0 for s in MEMBER_STATUSES}
    rows = []
    for m in members:
        counts[m.status] = counts.get(m.status, 0) + 1
        mine = contacts.get(m.user_id, [])
        email = next((c for c in mine if c.kind == "email"), None)
        rows.append({
            "member_id": m.id,
            "name": users[m.user_id].username or "",
            "status": m.status,
            "joined_at": _iso(m.joined_at),
            "email": email.address if email else None,
            "email_verified": bool(email and email.verified_at),
            "channels": sorted({c.kind for c in mine} | ({"telegram"} if users[m.user_id].telegram_id and users[m.user_id].telegram_id.isdigit() else set())),
        })
    counts["total"] = len(members)
    sent = await _log_counts(db, fractal.id)
    can = fractal.status in CAN_CHANGE
    return {
        "slug": fractal.slug,
        "name": fractal.name,
        "description": fractal.description or "",
        "status": fractal.status,
        "start_at": _iso(fractal.start_date),
        "checkin_opens_at": _iso(checkin_opens_at(fractal)),
        "checkin_closes_at": _iso(checkin_closes_at(fractal)),
        "min_participants": cfg["min_participants"],
        "counts": counts,
        "members": rows,
        "schedule": schedule_of(fractal, now, sent),
        "can": {"start": can, "postpone": can, "cancel": fractal.status in CAN_CANCEL,
                "message": fractal.status != "cancelled", "start_circles": fractal.status == "opening"},
        "opening": opening_view(fractal, now, include_embed=False),
        "video": _host_video(cfg["video"]),
        "stuck": await recent_stuck(db, fractal),
        "invite_url": invite_url(fractal),
        "ics_url": ics_url(fractal),
        "server_time": _iso(now),
    }


# ---------------------------------------------------------------- calendar file

def _ics_escape(value: str) -> str:
    value = "".join(ch for ch in str(value) if ch in "\n" or ord(ch) >= 32 and ord(ch) != 127)
    return value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\n").replace("\n", "\\n")


def _ics_fold(line: str) -> List[str]:
    """RFC 5545: lines are at most 75 octets; continuation lines start with a space."""
    out, current, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        limit = 75 if not out else 74
        if size + n > limit:
            out.append(current)
            current, size = "", 0
        current += ch
        size += n
    out.append(current)
    return [out[0]] + [" " + part for part in out[1:]]


def ics_for(fractal: Fractal, now: Optional[datetime] = None) -> str:
    """A one-event calendar file (CRLF line endings) for the start of the meeting.
    The event is 30-60 minutes long: it marks the kick-off, not the whole round."""
    now = _now(now)
    start = _aware(fractal.start_date).astimezone(timezone.utc)
    minutes = min(max(meeting_config(fractal)["round_time"], 30), 60)
    stamp = "%Y%m%dT%H%M%SZ"
    description = (fractal.description or "").strip()
    description = (description + "\n\n" if description else "") + f"Sign up and check in: {invite_url(fractal)}"
    host = (_base().split("://", 1)[-1].split("/")[0]) or "fractal"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Fractal//Meetings//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{fractal.slug}@{host}",
        f"DTSTAMP:{now.astimezone(timezone.utc).strftime(stamp)}",
        f"DTSTART:{start.strftime(stamp)}",
        f"DTEND:{(start + timedelta(minutes=minutes)).strftime(stamp)}",
        f"SUMMARY:{_ics_escape(fractal.name)}",
        f"DESCRIPTION:{_ics_escape(description)}",
        f"URL:{invite_url(fractal)}",
        "STATUS:CANCELLED" if fractal.status == "cancelled" else "STATUS:CONFIRMED",
        "END:VEVENT",
        "END:VCALENDAR",
    ]
    return "".join(folded + "\r\n" for line in lines for folded in _ics_fold(line))


# ---------------------------------------------------------------- host actions

async def host_start(db: AsyncSession, fractal: Fractal, now: Optional[datetime] = None) -> Fractal:
    """"Start now": the meeting begins at once with the people who have checked in, whatever
    min_participants says. With an opening video that means the opening starts (Circles form when
    it ends or when the host presses "Start circles now")."""
    now = _now(now)
    if fractal.status not in CAN_CHANGE:
        raise Conflict("this meeting cannot be started now", status=fractal.status)
    if not await members_of(db, fractal.id, "confirmed"):
        raise Conflict("nobody has checked in yet", status=fractal.status)
    fractal.start_date = now
    await db.commit()
    await _begin(db, fractal, now)
    return fractal


async def start_circles(db: AsyncSession, fractal: Fractal, now: Optional[datetime] = None) -> Fractal:
    """Host: "Start circles now" while the opening video runs. Sorts the people who have
    checked in (whatever min_participants says, like "Start now"). Safe to press twice:
    the second press finds the meeting already started and says so."""
    now = _now(now)
    if fractal.status != "opening":
        raise Conflict("the opening is not running", status=fractal.status)
    if not await members_of(db, fractal.id, "confirmed"):
        raise Conflict("nobody has checked in yet", status=fractal.status)
    await _start(db, fractal, now)
    return fractal


async def postpone(db: AsyncSession, fractal: Fractal, new_start: datetime,
                   now: Optional[datetime] = None) -> Fractal:
    """Set a new start time (also how a `postponed` meeting is put back on the
    schedule). Everybody must check in again for the new time and gets the schedule
    re-sent, so earlier reminders/check-in messages are forgotten."""
    now = _now(now)
    if fractal.status not in CAN_CHANGE:
        raise Conflict("this meeting cannot be rescheduled now", status=fractal.status)
    if new_start.tzinfo is None:
        raise Invalid("start_at needs a timezone", field="start_at")
    new_start = new_start.astimezone(timezone.utc)
    if new_start <= now + timedelta(minutes=5) or new_start > now + timedelta(days=366):
        raise Invalid("the new start must be between 5 minutes and a year from now", field="start_at")
    fractal.start_date = new_start
    fractal.status = "waiting"
    _set_opening_started(fractal, None)   # the opening starts again at the new time
    await db.execute(update(FractalMember).where(
        FractalMember.fractal_id == fractal.id, FractalMember.left_at.is_(None))
        .values(status="signed_up", confirmed_at=None))
    await db.execute(delete(NotificationLog).where(
        NotificationLog.fractal_id == fractal.id, NotificationLog.kind.notin_(KEEP_ON_RESCHEDULE)))
    await db.commit()
    await _notify_members(db, fractal, "rescheduled", await members_of(db, fractal.id))
    return fractal


async def cancel(db: AsyncSession, fractal: Fractal, now: Optional[datetime] = None) -> Fractal:
    if fractal.status not in CAN_CANCEL:
        raise Conflict("this meeting cannot be cancelled now", status=fractal.status)
    fractal.status = "cancelled"
    await db.commit()
    await _notify_members(db, fractal, "cancelled", await members_of(db, fractal.id))
    return fractal


async def broadcast(db: AsyncSession, fractal: Fractal, text: str, now: Optional[datetime] = None) -> int:
    """The host's "message everyone". Goes to everyone signed up or checked in,
    on every channel they have. Returns how many people it was addressed to."""
    if fractal.status == "cancelled":
        raise Conflict("this meeting is cancelled", status=fractal.status)
    text = _clean_text(text, 1000, "message", required=True)
    members = [m for m in await members_of(db, fractal.id) if m.status in ("signed_up", "confirmed")]
    await _notify_members(db, fractal, "host_message", members, dedupe=False, extra_ctx={"message": text})
    return len(members)


async def _notify_members(db, fractal: Fractal, event: str, members: List[FractalMember],
                          dedupe: bool = True, extra_ctx: Optional[dict] = None) -> dict:
    per_user = {m.user_id: {"personal_url": personal_url(fractal, m)} for m in members}
    return await notify(db, [m.user_id for m in members], event, {**message_ctx(fractal), **(extra_ctx or {})},
                        fractal_id=fractal.id, per_user=per_user, dedupe=dedupe)


# ---------------------------------------------------------------- starting

async def _begin(db: AsyncSession, fractal: Fractal, now: datetime) -> None:
    """The meeting's start moment: run the opening video first when there is one, else form Circles."""
    if has_opening(fractal):
        await _begin_opening(db, fractal, now)
    else:
        await _start(db, fractal, now)


async def _begin_opening(db: AsyncSession, fractal: Fractal, now: datetime) -> None:
    """status -> opening; remember when. Circles form later (opening ends / host presses the button)."""
    fractal.status = "opening"
    _set_opening_started(fractal, now)
    await db.commit()
    await _send_opening_started(db, fractal)


async def _send_opening_started(db: AsyncSession, fractal: Fractal) -> None:
    """"The opening is live, join here" to everyone who is checked in. Sent once per person
    (every tick tries again, so people who check in during the grace minutes get it too)."""
    members = await members_of(db, fractal.id, "confirmed")
    done = (await _already_sent(db, fractal.id, ["opening_started"]))["opening_started"]
    todo = [m for m in members if m.user_id not in done]
    if todo:
        cfg = meeting_config(fractal)["opening"]
        await _notify_members(db, fractal, "opening_started", todo,
                              extra_ctx={"opening_minutes": str(cfg.get("minutes") or "")})


async def _start(db: AsyncSession, fractal: Fractal, now: datetime) -> None:
    """Sort the confirmed people into Circles, mark everybody else no_show, tell them.
    Safe to repeat: a round that already exists is not created twice."""
    confirmed = await get_confirmed_fractal_members_repo(db, fractal.id)
    await db.execute(update(FractalMember).where(
        FractalMember.fractal_id == fractal.id, FractalMember.left_at.is_(None),
        FractalMember.status == "signed_up").values(status="no_show"))
    await db.commit()
    if await get_all_rounds_for_fractal_repo(db, fractal.id):
        await open_fractal_repo(db, fractal.id)  # an earlier attempt got as far as creating the round
    else:
        await fractal_service.start_fractal(db, fractal.id, members=confirmed, now=now, legacy_notify=False)
    await db.refresh(fractal)
    await _send_started(db, fractal, [m.user_id for m in confirmed], now)


async def _send_started(db: AsyncSession, fractal: Fractal, user_ids: List[int], now: datetime) -> None:
    members = {m.user_id: m for m in await members_of(db, fractal.id)}
    per_user = {}
    for uid in user_ids:
        member = members.get(uid)
        if member is None:
            continue
        circle = await _circle_info(db, fractal, uid)
        extra = {"personal_url": personal_url(fractal, member)}
        if circle:
            others = circle["others"]
            who = (", ".join(others[:-1]) + " and " + others[-1]) if len(others) > 1 else (others[0] if others else "")
            extra["circle"] = (f"You are in Circle {circle['circle_number']} of {circle['circle_count']}"
                               + (f", with {who}." if who else ", on your own for now."))
            extra["round_end_utc"] = format_utc(datetime.fromisoformat(circle["round_ends_at"])) if circle["round_ends_at"] else ""
        per_user[uid] = extra
    await notify(db, list(per_user), "started", message_ctx(fractal), fractal_id=fractal.id, per_user=per_user)


# ---------------------------------------------------------------- the poller

async def run_schedule(db: AsyncSession, now: Optional[datetime] = None) -> None:
    """One poller tick for everything that has not started yet. Idempotent."""
    now = _now(now)
    try:
        fractals = (await db.execute(select(Fractal).where(Fractal.status.in_(POLLED))
                                     .order_by(Fractal.start_date.asc()))).scalars().all()
    except Exception as exc:
        logger.warning("meeting schedule: could not list fractals: %s", type(exc).__name__)
        await db.rollback()
        return
    for fractal in fractals:
        try:
            await _advance(db, fractal, now)
        except Exception:
            logger.error("meeting schedule failed for fractal %s:\n%s", fractal.id, traceback.format_exc())
            await db.rollback()
    # Last: tell the host script that a Jitsi call is (about to be) needed. Never raises, writes nothing when no call is due.
    await video_wake.refresh(db, now)


async def advance(db: AsyncSession, fractal: Fractal, now: Optional[datetime] = None) -> None:
    """The poller's step for ONE meeting (reminders, check-in opens, start or postpone, opening ends). Idempotent.
    The demo's time machine (services/demo_service.py) calls this after it has moved the meeting's own schedule."""
    await _advance(db, fractal, _now(now))


async def _advance(db: AsyncSession, fractal: Fractal, now: datetime) -> None:
    start = _aware(fractal.start_date)
    if not is_meeting(fractal):
        # Older fractals: no reminders or check-in; they start on time with everybody who joined.
        if start <= now:
            await fractal_service.start_fractal(db, fractal.id, now=now)
        return
    if fractal.status == "opening":
        ends = opening_ends_at(fractal)
        if ends is None or now >= ends:
            await _start_or_postpone(db, fractal, now, opening_done=True)
        else:
            await _send_opening_started(db, fractal)
        return
    if now >= start:
        await _start_or_postpone(db, fractal, now)
    elif now >= checkin_opens_at(fractal):
        if fractal.status == "waiting":
            fractal.status = "checkin"
            await db.commit()
        await _send_checkin_open(db, fractal)
    else:
        await _send_reminders(db, fractal, now)


async def _already_sent(db: AsyncSession, fractal_id: int, kinds: List[str]) -> Dict[str, set]:
    rows = await db.execute(select(NotificationLog.kind, NotificationLog.user_id).where(
        NotificationLog.fractal_id == fractal_id, NotificationLog.kind.in_(kinds)))
    sent: Dict[str, set] = {k: set() for k in kinds}
    for kind, user_id in rows.all():
        sent[kind].add(user_id)
    return sent


def due_reminder(fractal: Fractal, member: FractalMember, now: datetime) -> Optional[str]:
    """The one reminder this person should get now, or None.

    Of the offsets (2w/3d/1d) that are due, only the most recent counts (after a
    long downtime nobody gets a stale "in two weeks"), and offsets whose moment was
    already past when the person signed up are never sent."""
    start, joined = _aware(fractal.start_date), _aware(member.joined_at)
    eligible = [k for k in meeting_config(fractal)["reminders"] if k in REMINDER_EVENTS
                and start - timedelta(minutes=k) <= now and start - timedelta(minutes=k) >= joined]
    return REMINDER_EVENTS[min(eligible)] if eligible else None


async def _send_reminders(db: AsyncSession, fractal: Fractal, now: datetime) -> None:
    members = [m for m in await members_of(db, fractal.id) if m.status in ("signed_up", "confirmed")]
    by_event: Dict[str, List[FractalMember]] = {}
    for m in members:
        event = due_reminder(fractal, m, now)
        if event:
            by_event.setdefault(event, []).append(m)
    if not by_event:
        return
    done = await _already_sent(db, fractal.id, list(by_event))
    for event, group in by_event.items():
        todo = [m for m in group if m.user_id not in done[event]]
        if todo:
            await _notify_members(db, fractal, event, todo)


async def _send_checkin_open(db: AsyncSession, fractal: Fractal) -> None:
    members = await members_of(db, fractal.id, "signed_up")  # late sign-ups get it on a later tick
    done = (await _already_sent(db, fractal.id, ["checkin_open"]))["checkin_open"]
    todo = [m for m in members if m.user_id not in done]
    if todo:
        await _notify_members(db, fractal, "checkin_open", todo)


async def _start_or_postpone(db: AsyncSession, fractal: Fractal, now: datetime, opening_done: bool = False) -> None:
    """The start moment. Too few checked in -> postponed. Otherwise the opening begins (when
    there is one), or the Circles form. `opening_done`: the opening just ended, so go straight
    to the Circles (the minimum is checked again: people may have declined meanwhile)."""
    confirmed = await members_of(db, fractal.id, "confirmed")
    if len(confirmed) < meeting_config(fractal)["min_participants"]:
        fractal.status = "postponed"
        _set_opening_started(fractal, None)
        await db.commit()
        ctx = {"confirmed_count": len(confirmed)}
        per_user = {m.user_id: {"personal_url": personal_url(fractal, m)} for m in confirmed}
        base = {**message_ctx(fractal), **ctx}
        await notify(db, list(per_user), "postponed", base, fractal_id=fractal.id, per_user=per_user)
        if fractal.host_user_id:
            await notify(db, [fractal.host_user_id], "postponed_host", {**base, "host_url": host_url(fractal)},
                         fractal_id=fractal.id)
        return
    if opening_done:
        await _start(db, fractal, now)
    else:
        await _begin(db, fractal, now)


# ---------------------------------------------------------------- "I'm stuck"

async def circle_number_of(db: AsyncSession, fractal: Fractal, user_id: int) -> Optional[dict]:
    """{"circle_number", "round_level"} of the person's Circle, or None."""
    info = await _circle_info(db, fractal, user_id)
    return {"circle_number": info["circle_number"], "round_level": info["round_level"]} if info else None


async def report_stuck(db: AsyncSession, fractal: Fractal, user_id: int, now: Optional[datetime] = None) -> HelpRequest:
    """A person in a Circle asks for help. Stored (the host page lists it) and mailed to the
    host. One per person per 5 minutes (RateLimited with retry_after seconds). Only new-flow
    meetings have a host to ask."""
    now = _now(now)
    if not is_meeting(fractal):
        raise Conflict("this fractal has no host to ask")
    if fractal.status != "open":
        raise Conflict("the meeting is not running now", status=fractal.status)
    circle = await circle_number_of(db, fractal, user_id)
    if circle is None:
        raise Forbidden("you are not in a Circle of this meeting")
    last = (await db.execute(select(HelpRequest).where(
        HelpRequest.fractal_id == fractal.id, HelpRequest.user_id == user_id)
        .order_by(HelpRequest.created_at.desc()).limit(1))).scalars().first()
    if last is not None:
        wait = _aware(last.created_at) + STUCK_COOLDOWN - now
        if wait > timedelta(0):
            raise RateLimited("you already asked a moment ago", retry_after=int(wait.total_seconds()) + 1)
    request = HelpRequest(fractal_id=fractal.id, user_id=user_id, created_at=now,
                          circle_number=circle["circle_number"], round_level=circle["round_level"])
    db.add(request)
    await db.commit()
    await db.refresh(request)
    recent = (await db.execute(select(func.count()).select_from(HelpRequest).where(
        HelpRequest.fractal_id == fractal.id, HelpRequest.created_at > now - timedelta(hours=1)))).scalar_one()
    if fractal.host_user_id and recent <= STUCK_MAILS_PER_HOUR:
        user = await db.get(User, user_id)
        await notify(db, [fractal.host_user_id], "stuck",
                     {**message_ctx(fractal), "person_name": _first_name(user), "circle_number": str(circle["circle_number"]),
                      "host_url": host_url(fractal)}, fractal_id=fractal.id, dedupe=False)
    return request


async def recent_stuck(db: AsyncSession, fractal: Fractal, limit: int = 20) -> List[dict]:
    """The latest "I'm stuck" messages, newest first, for the host page (first names only)."""
    rows = (await db.execute(select(HelpRequest, User).join(User, User.id == HelpRequest.user_id).where(
        HelpRequest.fractal_id == fractal.id).order_by(HelpRequest.created_at.desc(), HelpRequest.id.desc())
        .limit(limit))).all()
    return [{"name": _first_name(user), "circle_number": req.circle_number, "round_level": req.round_level,
             "at": _iso(req.created_at)} for req, user in rows]


# ---------------------------------------------------------------- startup helper

async def backfill_slugs(conn) -> int:
    """Give every fractal that has no slug one (run at startup; idempotent).
    `conn` is an async SQLAlchemy connection. Returns how many were filled."""
    from sqlalchemy import text
    ids = [r[0] for r in (await conn.execute(text("SELECT id FROM fractals WHERE slug IS NULL ORDER BY id"))).all()]
    if not ids:
        return 0
    taken = {r[0] for r in (await conn.execute(text("SELECT slug FROM fractals WHERE slug IS NOT NULL"))).all()}
    for fractal_id in ids:
        slug = generate_slug()
        while slug in taken:
            slug = generate_slug()
        taken.add(slug)
        await conn.execute(text("UPDATE fractals SET slug = :slug WHERE id = :id"), {"slug": slug, "id": fractal_id})
    return len(ids)
