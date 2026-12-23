# app/routers/meetings_router.py
"""JSON API for meetings, mounted at /api/v1/meetings (see main.py).

All times are ISO-8601 strings in UTC ("2027-01-10T17:00:00+00:00"); requests may use
any offset but must have one. Errors are `{"detail": {"code", "message", ...}}` with
401-style problems as 403, unknown meeting 404, wrong state 409, bad input 422,
too many requests 429.

    POST /                          create          -> 201 {slug, invite_url, host_url, ics_url, start_at, status}
    GET  /{slug}                    public info     -> meeting_service.public_view
    POST /{slug}/signup             {email, name?} or {channel:"telegram"}
                                    -> {ok, channel:"email", next:"check_email"}  (always the same answer:
                                       it does not say whether the address was already known)
                                       or {ok, channel:"telegram", telegram_url}
    GET  /verify/{token}?slug=      verify the email -> {verified: true, me_path|null}
    GET  /{slug}/me/{token}         one person's state     -> meeting_service.member_view
    POST /{slug}/me/{token}/confirm | /decline             -> member_view
    GET  /{slug}/host/{token}       counts, list, schedule -> meeting_service.host_view
    POST /{slug}/host/{token}/start | /cancel              -> host_view
    POST /{slug}/host/{token}/start_circles                -> host_view  (while the opening video runs)
    POST /{slug}/host/{token}/postpone  {start_at}         -> host_view
    POST /{slug}/host/{token}/message   {text}             -> {recipients}
    POST /{slug}/me/{token}/stuck   "I'm stuck": tells the host; 429 + retry_after within 5 minutes
    POST /{slug}/me/{token}/video   "Join your Circle's call": makes the call token for THIS person's own Circle
                                    -> {ok, ready, provider, room, domain, jwt, join_url, link, help}; ready=false (no jwt)
                                       while Jitsi is still starting; 403 not_in_circle, 409 video_unavailable|round_over,
                                       429 rate_limited. Never cached; the token is not in any page.
    POST /{slug}/me/{token}/email   {email}                -> {ok, next:"check_email"} (same answer whatever the address)
    GET  /{slug}/event.ics          calendar file (text/calendar)
    GET  /plan?people=&group_size=&min_circle=   projected rounds for the host form
                                    -> {rounds:[{round,people,circles,sizes}], total_rounds, max_circle_size}

The human pages (/m/...) are in routers/meeting_pages.py.
"""
import ipaddress
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.db.session import get_async_session as get_db
from services import meeting_service as meetings
from services.ratelimit import SlidingWindowLimiter
from services.tokens import TokenConfigError
from domain.fractal_logic import MAX_PLANNED_PEOPLE, MIN_CIRCLE_DEFAULT, plan_rounds

router = APIRouter()

# Per IP. A classroom shares one address, so these are generous; they stop scripts, not people.
signup_limiter = SlidingWindowLimiter(limit=20, window_seconds=600)
create_limiter = SlidingWindowLimiter(limit=10, window_seconds=3600)
message_limiter = SlidingWindowLimiter(limit=10, window_seconds=3600)  # per meeting
# Per person (not per IP: a classroom shares one). One press of "Join" while Jitsi starts retries every 3 s for 90 s = 30 calls.
video_limiter = SlidingWindowLimiter(limit=60, window_seconds=600)
# Per IP as well, for the video call token: a classroom of 40 people who all press Join at once is ~1200 calls, so
# this is wide; it stops one address from minting tokens in a loop with a stolen link.
video_ip_limiter = SlidingWindowLimiter(limit=1500, window_seconds=600)
# "I'm stuck" per IP (per person it is one in 5 minutes): the host's inbox and page are protected from one address.
stuck_ip_limiter = SlidingWindowLimiter(limit=60, window_seconds=600)
# Wrong or made-up links (/me/, /host/, /verify/, /stop/) per IP: only failures are counted. Nobody who has a real
# link gets near this; someone trying links one after another is stopped. Tokens are ~190 bits, this is hygiene.
bad_link_limiter = SlidingWindowLimiter(limit=40, window_seconds=600)


def client_ip(request: Request) -> str:
    """The caller's address. Behind our own nginx the socket peer is a private address and
    the real client is the LAST X-Forwarded-For entry (the one nginx appended: nginx's
    `$proxy_add_x_forwarded_for` puts the address it saw last, so earlier entries, which a client can
    invent, are ignored). A peer that is not private (someone reaching the container's own port) is
    taken as it is and its X-Forwarded-For is ignored. IPv6 addresses count per /64 (one household or
    one rented prefix has billions of them)."""
    peer = request.client.host if request.client else "unknown"
    try:
        private = ipaddress.ip_address(peer).is_private
    except ValueError:
        private = False
    forwarded = request.headers.get("x-forwarded-for", "")
    address = forwarded.split(",")[-1].strip()[:64] if private and forwarded else peer
    try:
        ip = ipaddress.ip_address(address)
        if ip.version == 6:
            return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    except ValueError:
        pass
    return address


def guard_probing(request: Request) -> None:
    """429 for an address that has recently tried many wrong links."""
    if bad_link_limiter.blocked(client_ip(request)):
        raise _too_many()


def note_bad_link(request: Request, exc: Exception) -> None:
    if isinstance(exc, (meetings.NotFound, meetings.Forbidden)):
        bad_link_limiter.record(client_ip(request))


def _http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, TokenConfigError):
        return HTTPException(503, {"code": "not_configured", "message": "The server is not set up for meeting links yet."})
    kinds = (meetings.NotFound, meetings.Forbidden, meetings.Invalid, meetings.Conflict, meetings.RateLimited)
    status = {
        meetings.NotFound: 404, meetings.Forbidden: 403, meetings.Invalid: 422, meetings.Conflict: 409,
        meetings.RateLimited: 429,
    }.get(next((t for t in kinds if isinstance(exc, t)), None), 500)
    detail = {"code": exc.code, "message": str(exc), **exc.extra}
    return HTTPException(status, detail)


def _too_many() -> HTTPException:
    return HTTPException(429, {"code": "rate_limited", "message": "Too many tries. Please wait a few minutes."})


async def _run(coro):
    """Await a service call and turn its errors into HTTP errors."""
    try:
        return await coro
    except (meetings.MeetingError, TokenConfigError) as exc:
        raise _http_error(exc) from None


# ---------------------------------------------------------------- bodies

class CreateBody(BaseModel):
    name: str = Field(max_length=300)
    start_at: datetime
    description: str = Field("", max_length=5000)
    round_time: Optional[int] = None          # minutes
    group_size: Optional[int] = None
    reminders: Optional[List[int]] = None     # minutes before start, subset of 20160, 4320, 1440, 60
    min_participants: int = 4
    max_participants: int = meetings.DEFAULT_MAX_PARTICIPANTS   # sign-up stops at this many people (default 500)
    checkin_minutes: int = 60
    video: Optional[dict] = None              # {provider: none|jitsi|link, rounds: "all"|N, link}
    opening: Optional[dict] = None            # {url (YouTube/Vimeo), minutes 1-120, kind "recorded"|"live"}
    host_email: Optional[str] = Field(None, max_length=320)
    host_name: Optional[str] = Field(None, max_length=200)


class SignupBody(BaseModel):
    email: Optional[str] = Field(None, max_length=320)
    name: Optional[str] = Field(None, max_length=200)
    channel: str = "email"


class EmailBody(BaseModel):
    email: str = Field(max_length=320)


class PostponeBody(BaseModel):
    start_at: datetime


class MessageBody(BaseModel):
    text: str = Field(max_length=5000)


# ---------------------------------------------------------------- routes

@router.post("", status_code=201)
@router.post("/", status_code=201, include_in_schema=False)
async def create_meeting(body: CreateBody, request: Request, db: AsyncSession = Depends(get_db)):
    if not create_limiter.allow(client_ip(request)):
        raise _too_many()
    created = await _run(meetings.create_meeting(db, **body.model_dump()))
    f = created.fractal
    return {
        "slug": f.slug,
        "invite_url": created.invite_url,
        "host_url": created.host_url,
        "ics_url": created.ics_url,
        "start_at": meetings._iso(f.start_date),
        "status": f.status,
    }


# Fixed paths first, so "verify" is never read as a slug.
@router.get("/verify/{token}")
async def verify_email(token: str, request: Request, slug: Optional[str] = None, db: AsyncSession = Depends(get_db)):
    guard_probing(request)
    try:
        result = await _run(meetings.verify_contact(db, token, slug))
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            bad_link_limiter.record(client_ip(request))
        raise
    return {"verified": True, "me_path": result.member_path}


@router.get("/plan")
async def plan(people: int = 40, group_size: Optional[int] = None, min_circle: int = MIN_CIRCLE_DEFAULT):
    """"40 people -> 3 rounds": the host form's projection, from the real grouping rules."""
    if group_size is None:
        group_size = meetings.meeting_defaults()["group_size"]
    if not 0 <= people <= MAX_PLANNED_PEOPLE or not 2 <= group_size <= 50 or not 2 <= min_circle <= 50:
        raise HTTPException(422, {"code": "invalid", "message": "people, group_size or min_circle out of range"})
    rounds = plan_rounds(people, group_size, min_circle)
    return {"rounds": rounds, "total_rounds": len(rounds), "group_size": group_size}


@router.get("/{slug}")
async def meeting_info(slug: str, db: AsyncSession = Depends(get_db)):
    fractal = await _run(meetings.get_by_slug(db, slug))
    return await meetings.public_view(db, fractal)


@router.post("/{slug}/signup")
async def signup(slug: str, body: SignupBody, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _run(meetings.get_by_slug(db, slug))
    if body.channel == "telegram":
        return {"ok": True, "channel": "telegram", "telegram_url": meetings.telegram_url(fractal)}
    if body.channel != "email":
        raise HTTPException(422, {"code": "invalid", "message": "channel must be email or telegram", "field": "channel"})
    if not signup_limiter.allow(client_ip(request)):
        raise _too_many()
    await _run(meetings.signup_email(db, fractal, body.email or "", body.name))
    return {"ok": True, "channel": "email", "next": "check_email"}


@router.get("/{slug}/event.ics")
async def event_ics(slug: str, db: AsyncSession = Depends(get_db)):
    fractal = await _run(meetings.get_by_slug(db, slug))
    return Response(
        meetings.ics_for(fractal),
        media_type="text/calendar; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fractal.slug}.ics"'},
    )


async def _me(db, slug: str, token: str, request: Request):
    guard_probing(request)
    try:
        fractal = await _run(meetings.get_by_slug(db, slug))
        member = await _run(meetings.member_by_token(db, fractal, token))
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            bad_link_limiter.record(client_ip(request))
        raise
    return fractal, member


@router.get("/{slug}/me/{token}")
async def my_state(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal, member = await _me(db, slug, token, request)
    return await meetings.member_view(db, fractal, member)


@router.post("/{slug}/me/{token}/confirm")
async def confirm(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal, member = await _me(db, slug, token, request)
    await _run(meetings.check_in(db, fractal, member, "confirm"))
    return await meetings.member_view(db, fractal, member)


@router.post("/{slug}/me/{token}/email")
async def add_email(slug: str, token: str, body: EmailBody, request: Request, db: AsyncSession = Depends(get_db)):
    fractal, member = await _me(db, slug, token, request)
    if not signup_limiter.allow(client_ip(request)):
        raise _too_many()
    await _run(meetings.add_email(db, fractal, member, body.email))
    return {"ok": True, "next": "check_email"}  # the same whether or not a mail was sent


@router.post("/{slug}/me/{token}/stuck")
async def stuck(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """"I'm stuck": a person with a personal link asks the host for help (rate-limited per person)."""
    fractal, member = await _me(db, slug, token, request)
    if not stuck_ip_limiter.allow(client_ip(request)):
        raise _too_many()
    await _run(meetings.report_stuck(db, fractal, member.user_id))
    return {"ok": True}


@router.post("/{slug}/me/{token}/video")
async def join_video(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """The call for this person. The JWT is made here, per request, only after the personal link has been
    checked and the person is shown to be in a Circle with video (meeting_service.video_join)."""
    fractal, member = await _me(db, slug, token, request)
    if not video_limiter.allow(f"{fractal.id}:{member.id}") or not video_ip_limiter.allow(client_ip(request)):
        raise _too_many()
    result = await _run(meetings.video_join(db, fractal, member))
    return JSONResponse(result, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.post("/{slug}/me/{token}/decline")
async def decline(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal, member = await _me(db, slug, token, request)
    await _run(meetings.check_in(db, fractal, member, "decline"))
    return await meetings.member_view(db, fractal, member)


async def _host(db, slug: str, token: str, request: Request):
    guard_probing(request)
    try:
        fractal = await _run(meetings.get_by_slug(db, slug))
        try:
            meetings.require_host(fractal, token)
        except (meetings.MeetingError, TokenConfigError) as exc:
            raise _http_error(exc) from None
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            bad_link_limiter.record(client_ip(request))
        raise
    return fractal


@router.get("/{slug}/host/{token}")
async def host_page(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _host(db, slug, token, request)
    return await meetings.host_view(db, fractal)


@router.post("/{slug}/host/{token}/start")
async def host_start(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _host(db, slug, token, request)
    await _run(meetings.host_start(db, fractal))
    return await meetings.host_view(db, fractal)


@router.post("/{slug}/host/{token}/start_circles")
async def host_start_circles(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _host(db, slug, token, request)
    await _run(meetings.start_circles(db, fractal))
    return await meetings.host_view(db, fractal)


@router.post("/{slug}/host/{token}/postpone")
async def host_postpone(slug: str, token: str, body: PostponeBody, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _host(db, slug, token, request)
    await _run(meetings.postpone(db, fractal, body.start_at))
    return await meetings.host_view(db, fractal)


@router.post("/{slug}/host/{token}/cancel")
async def host_cancel(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _host(db, slug, token, request)
    await _run(meetings.cancel(db, fractal))
    return await meetings.host_view(db, fractal)


@router.post("/{slug}/host/{token}/message")
async def host_message(slug: str, token: str, body: MessageBody, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _host(db, slug, token, request)
    if not message_limiter.allow(f"{fractal.id}"):
        raise _too_many()
    count = await _run(meetings.broadcast(db, fractal, body.text))
    return {"recipients": count}
