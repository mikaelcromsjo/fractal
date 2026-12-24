# app/routers/demo_router.py
"""The demo (see services/demo_service.py).

Pages (no prefix, mounted by main.py):
    GET  /demo                 start page: "Standard" or "With video call", a plain explanation, Start
    POST /demo/start           the same button without JavaScript (form field `version`) -> 303 to the invite page

JSON API (mounted at /api/v1/demo):
    POST /start                {version: "standard"|"video", seed?}   -> 201 {slug, invite_path, version}
                               per address: 5 demos an hour; at most 30 demos at a time (503 when full)
    GET  /{slug}               the director's text for the invite page (no token yet) -> {step: 1, ...}
    POST /{slug}/signup        {name?}  -> {ok, me_path}   (name only: no email is asked for or kept)
    GET  /{slug}/{token}       the director's state for the visitor with this personal token (see demo_service.director_state)
    POST /{slug}/{token}/step  {from: <step number shown>, action: <the button's action>} -> state + {applied, moments?}
                               one step at a time; pressing twice (or from an old page) changes nothing more

Only meetings made by the demo (meta.demo) answer here: anything else is a plain 404. Tokens are the same personal
tokens as /m/<slug>/me/<token> (compared in constant time by meeting_service); they are never logged.
"""
import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from infrastructure.db.session import get_async_session as get_db
from routers import meeting_pages, meetings_router
from routers.meetings_router import _http_error, _run, _too_many, client_ip
from services import demo_service, meeting_service as meetings
from services.ratelimit import SlidingWindowLimiter
from services.tokens import TokenConfigError

api = APIRouter()
pages = APIRouter()

# Per address. A classroom shares one address, so the hour is generous for people and still stops a script.
START_PER_HOUR = int(os.environ.get("DEMO_START_PER_HOUR", "5"))     # per IP; the dev stack raises it for the simulation
start_limiter = SlidingWindowLimiter(limit=START_PER_HOUR, window_seconds=3600)
signup_limiter = SlidingWindowLimiter(limit=30, window_seconds=3600)
step_limiter = SlidingWindowLimiter(limit=600, window_seconds=600)   # per personal token: the bar polls every 3 s


class StartBody(BaseModel):
    version: str = "standard"
    seed: Optional[int] = Field(None, ge=1, le=2 ** 31 - 1)


class SignupBody(BaseModel):
    name: Optional[str] = Field(None, max_length=200)


class StepBody(BaseModel):
    from_: int = Field(alias="from")
    action: str = Field(max_length=40)

    class Config:
        populate_by_name = True


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, demo_service.DemoBusy):
        return HTTPException(503, {"code": exc.code, "message": str(exc)})
    return _http_error(exc)


async def _start(db: AsyncSession, request: Request, version: str, seed: Optional[int]):
    if not start_limiter.allow(client_ip(request)):
        raise _too_many()
    try:
        return await demo_service.create_demo(db, version, seed=seed)
    except (meetings.MeetingError, TokenConfigError) as exc:
        raise _error(exc) from None


# ---------------------------------------------------------------- JSON API

@api.post("/start", status_code=201)
async def start(body: StartBody, request: Request, db: AsyncSession = Depends(get_db)):
    created = await _start(db, request, body.version, body.seed)
    return {"slug": created.fractal.slug, "invite_path": created.invite_path,
            "version": (created.fractal.meta or {}).get("demo_version")}


async def _demo_meeting(db: AsyncSession, slug: str):
    try:
        fractal = await meetings.get_by_slug(db, slug)
    except (meetings.MeetingError, TokenConfigError) as exc:
        raise _error(exc) from None
    if not meetings.is_demo(fractal):
        raise HTTPException(404, {"code": "not_found", "message": "meeting not found"})
    return fractal


@api.get("/{slug}")
async def invite_state(slug: str, db: AsyncSession = Depends(get_db)):
    fractal = await _demo_meeting(db, slug)
    return demo_service.invite_state(fractal)


@api.post("/{slug}/signup")
async def signup(slug: str, body: SignupBody, request: Request, db: AsyncSession = Depends(get_db)):
    fractal = await _demo_meeting(db, slug)
    if not signup_limiter.allow(client_ip(request)):
        raise _too_many()
    try:
        result = await demo_service.signup_demo(db, fractal, body.name)
    except (meetings.MeetingError, TokenConfigError) as exc:
        raise _error(exc) from None
    return {"ok": True, "me_path": result.me_path}


async def _me(db: AsyncSession, slug: str, token: str, request: Request):
    meetings_router.guard_probing(request)
    try:
        fractal = await _demo_meeting(db, slug)
        member = await _run(meetings.member_by_token(db, fractal, token))
    except HTTPException as exc:
        if exc.status_code in (403, 404):
            meetings_router.bad_link_limiter.record(client_ip(request))
        raise
    return fractal, member


@api.get("/{slug}/{token}")
async def state(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    fractal, member = await _me(db, slug, token, request)
    return await demo_service.director_state(db, fractal, member)


@api.post("/{slug}/{token}/step")
async def press(slug: str, token: str, body: StepBody, request: Request, db: AsyncSession = Depends(get_db)):
    fractal, member = await _me(db, slug, token, request)
    if not step_limiter.allow(f"{fractal.id}:{member.id}"):
        raise _too_many()
    try:
        return await demo_service.step(db, fractal, member, body.from_, body.action)
    except (meetings.MeetingError, TokenConfigError) as exc:
        raise _error(exc) from None


# ---------------------------------------------------------------- pages

@pages.get("/demo", response_class=HTMLResponse)
async def demo_page(request: Request, error: Optional[str] = None):
    return meeting_pages.render(request, "demo_start.html", page="demo", title="Try a Fractal Circle meeting",
                                video_available=True, start_error=error)


@pages.post("/demo/start")
async def demo_start_form(request: Request, db: AsyncSession = Depends(get_db)):
    form = await meeting_pages._form(request)
    version = form.get("version", "standard")
    try:
        created = await _start(db, request, version, None)
    except HTTPException as exc:
        text = ("Many people are trying the demo right now. Please try again in a few minutes."
                if exc.status_code in (429, 503) else "That version is not available. Please pick the other one.")
        return meeting_pages.render(request, "demo_start.html", status=exc.status_code, page="demo",
                                    title="Try a Fractal Circle meeting", video_available=True,
                                    start_error=text)
    return RedirectResponse(created.invite_path, status_code=303, headers={"Referrer-Policy": "no-referrer"})


@pages.get("/demo/{slug}/call/{token}", response_class=HTMLResponse)
async def demo_call_page(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    """The SIMULATED call of the "With video call" version ("Join your Circle's call" on the personal page links here).
    It never touches Jitsi: no JWT, no wake file, no sound, no camera. templates/demo_call.html draws the tiles (silent
    moving puppets, static/demo_call.js) from `call` = demo_service.call_info(...). The director bars (footer and top panel) stay on this page: the call is a step of the
    video version; "Leave" ends it and goes back to the personal page."""
    if (blocked := meeting_pages._probing_page(request)) is not None:
        return blocked
    try:
        fractal = await meetings.get_by_slug(db, slug)
        if not meetings.is_demo(fractal):
            raise meetings.NotFound("meeting not found")
        member = await meetings.member_by_token(db, fractal, token)
        call = await demo_service.call_info(db, fractal, member)
        if call is None:
            if (fractal.meta or {}).get("demo_version") != "video":
                raise meetings.NotFound("no call in this demo")
            return RedirectResponse(meetings.personal_path(fractal, member), status_code=303,
                                    headers={"Referrer-Policy": "no-referrer"})
    except (meetings.MeetingError, TokenConfigError) as exc:
        meetings_router.note_bad_link(request, exc)
        return meeting_pages.error_page(request, exc)
    return meeting_pages.render(request, "demo_call.html", private=True, page="call", title="Your Circle's call (demo)",
                                call=call, me_path=meetings.personal_path(fractal, member),
                                demo=demo_service.page_info(fractal))
