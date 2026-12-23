# app/routers/meeting_pages.py
"""The human pages of the meeting flow, mounted without a prefix (see main.py):

    GET  /m/new                          host form (creates through the JSON API)
    GET  /m/{slug}                       public invite page
    POST /m/{slug}/signup                sign-up form without JavaScript (the page uses the API when it can)
    GET  /m/{slug}/event.ics             calendar file (same as the API one; some apps want a stable short URL)
    GET  /m/{slug}/verify/{token}        "You're in" after the email link
    GET  /m/{slug}/me/{token}            personal page: one screen, chosen by meeting_service.ui_state
    POST /m/{slug}/me/{token}/confirm|decline   the check-in buttons without JavaScript -> 303 back to the page
    GET  /m/{slug}/host/{token}          host page

Rules for every page here:
  * user text (names, descriptions) is escaped by the Mako default filter `h`; nothing in the
    templates uses `| n` on user text; JSON for scripts goes through js_json();
  * a wrong slug and a wrong token give the SAME friendly 404 page (no hint which part was wrong);
  * pages that carry a token send `Cache-Control: no-store`, `Referrer-Policy: no-referrer` and are not indexed;
  * tokens are checked only through meeting_service (tokens.py), never compared here.
"""
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from domain.fractal_logic import plan_rounds
from infrastructure.db.session import get_async_session as get_db
from routers import meetings_router
from routers.fractal_routers import templates
from services import demo_service, embed, meeting_service as meetings, video
from services.tokens import TokenConfigError

logger = logging.getLogger(__name__)
router = APIRouter()

# Video is switched on (Phase 4). True would put "coming soon" labels back on the host form and hide the waiting-room hint.
VIDEO_COMING_SOON = False

# The example the waiting room offers for a 2-minute look around: the same demo tree the dashboard's
# "View a demo: Freedom Network (AI demo)" button opens (templates/dashboard.html, setupFractalPicker).
DEMO_URL = "/api/v1/fractals/16/tree_view"

# Origins the personal page may put in an iframe (Content-Security-Policy frame-src). The Jitsi host is added
# per request (personal_csp) because it comes from the settings and may be empty.
FRAME_SRC = list(embed.FRAME_ORIGINS)


# Telegram web clients show a Mini App in an iframe on these origins (the phone and desktop apps use a native
# web view and ignore frame-ancestors). Only the pages the bot opens as a Mini App may be framed by them:
# /m/new (the "Create" button) and the personal / host pages (the web_app buttons in reminders and "stuck" mails).
TELEGRAM_ANCESTORS = "https://web.telegram.org https://*.telegram.org"
FRAMEABLE_BY_TELEGRAM = {"new", "me", "host"}


DEMO_MEDIA_SRC = ["'self'"]   # the demo's spoken opening (static/demo/opening.mp3); no blob:, no other origin


def page_csp(page: str, private: bool = False, extra: Optional[dict] = None) -> str:
    """Content-Security-Policy for one of our pages.

        default-src 'self'      nothing loads from anywhere else unless a line below says so
        script-src 'self'       no inline script anywhere: every page uses a file under /static (the JSON in
                                <script type="application/json"> is data, not code)
        style-src ... inline    the templates use a few style="" attributes; styles cannot run code
        frame-ancestors         'none' (nobody may frame the page) except for the Telegram Mini App pages
        frame-src / script-src / connect-src additions: only the personal page (opening video, Jitsi call), see `extra`
    """
    extra = extra or {}
    telegram = page in FRAMEABLE_BY_TELEGRAM or (page == "error" and private)
    parts = {
        "default-src": ["'self'"],
        "script-src": ["'self'"] + extra.get("script-src", []),
        "style-src": ["'self'", "'unsafe-inline'"],
        "img-src": ["'self'", "data:"],
        "connect-src": ["'self'"] + extra.get("connect-src", []),
        "frame-src": extra.get("frame-src") or ["'none'"],
        "object-src": ["'none'"],
        "base-uri": ["'none'"],
        "form-action": ["'self'"],
        "frame-ancestors": TELEGRAM_ANCESTORS.split() if telegram else ["'none'"],
    }
    if extra.get("media-src"):   # only the demo's opening (a voice file from our own server) plays sound
        parts["media-src"] = extra["media-src"]
    return "; ".join(f"{name} {' '.join(values)}" for name, values in parts.items())


def personal_csp(demo: bool = False) -> str:
    """The personal page also shows an opening video and a call, so it may frame the video hosts and the Jitsi
    host, load Jitsi's external_api.js (when someone presses Join) and talk to Jitsi (https and wss)."""
    jitsi = video.jitsi_origin()
    return page_csp("me", True, {
        "frame-src": FRAME_SRC + ([jitsi] if jitsi else []),
        "script-src": [jitsi] if jitsi else [],
        "connect-src": [jitsi, "wss://" + video.jitsi_domain()] if jitsi else [],
        "media-src": DEMO_MEDIA_SRC if demo else [],
    })

_STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")


def _asset_version() -> str:
    """Changes when a static file changes, so phones do not keep an old script."""
    latest = 0
    try:
        for name in os.listdir(_STATIC):
            if name.startswith(("meeting", "demo")) and name.endswith((".js", ".css")):
                latest = max(latest, int(os.path.getmtime(os.path.join(_STATIC, name))))
        for name in os.listdir(os.path.join(_STATIC, "demo")):       # the demo's data files (choreography, narration)
            latest = max(latest, int(os.path.getmtime(os.path.join(_STATIC, "demo", name))))
    except OSError:
        pass
    return str(latest)


# ---------------------------------------------------------------- helpers

def js_json(obj) -> str:
    """JSON that is safe inside <script type="application/json"> (no </script>, no HTML comment start)."""
    return (json.dumps(obj, ensure_ascii=True)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def _dt(iso: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(iso).astimezone(timezone.utc) if iso else None


def utc_full(iso: Optional[str]) -> str:
    dt = _dt(iso)
    return meetings.format_utc(dt) if dt else ""


def utc_short(iso: Optional[str]) -> str:
    dt = _dt(iso)
    return f"{dt:%a} {dt.day} {dt:%b}, {dt:%H:%M} UTC" if dt else ""


def utc_hm(iso: Optional[str]) -> str:
    dt = _dt(iso)
    return f"{dt:%H:%M}" if dt else ""


def human_left(iso: Optional[str], now: Optional[datetime] = None) -> str:
    """Same wording as the countdown in static/meetings.js, so the page reads right before any script runs."""
    dt = _dt(iso)
    if dt is None:
        return ""
    seconds = max(0, int(((dt - (now or datetime.now(timezone.utc))).total_seconds())))
    d, rest = divmod(seconds, 86400)
    h, rest = divmod(rest, 3600)
    m, sec = divmod(rest, 60)
    if d >= 1:
        return f"{d} {'day' if d == 1 else 'days'} {h} {'hour' if h == 1 else 'hours'}"
    if h >= 1:
        return f"{h} {'hour' if h == 1 else 'hours'} {m} min"
    return f"{m}:{sec:02d}"


def render(request: Request, template: str, *, status: int = 200, private: bool = False,
           headers: Optional[dict] = None, **ctx) -> HTMLResponse:
    ctx.setdefault("page_data", js_json({}))
    ctx.setdefault("demo", None)   # set (demo_service.page_info) for a demo meeting: adds the director bar
    ctx.update(
        request=request, now_iso=datetime.now(timezone.utc).isoformat(), v=_asset_version(), private=private,
        utc_full=utc_full, utc_short=utc_short, utc_hm=utc_hm, human_left=human_left,
    )
    html = templates.get_template(template).render(**ctx)
    headers = {"Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
               "Content-Security-Policy": page_csp(ctx.get("page", ""), private, {"media-src": DEMO_MEDIA_SRC} if ctx.get("demo") else None),
               **(headers or {})}
    if "'none'" in headers["Content-Security-Policy"].split("frame-ancestors", 1)[1]:
        headers.setdefault("X-Frame-Options", "DENY")   # old browsers; the Telegram pages must stay frameable
    if private:
        headers["Cache-Control"] = "no-store"
        headers["X-Robots-Tag"] = "noindex, nofollow"
    return HTMLResponse(html, status_code=status, headers=headers)


def error_page(request: Request, exc: Exception, private: bool = True) -> HTMLResponse:
    """One friendly page for every failure. Unknown meeting and wrong link look exactly the same."""
    if isinstance(exc, TokenConfigError):
        return render(request, "meeting_error.html", status=503, private=private, page="error",
                      title="Not available", heading="Not available yet",
                      message="This site is not fully set up for meeting links yet. Please try again later.",
                      show_home=True)
    if isinstance(exc, (meetings.NotFound, meetings.Forbidden)):
        return render(request, "meeting_error.html", status=404, private=private, page="error",
                      title="Link not found", heading="We could not open this page",
                      message="The link may be incomplete or out of date. Open the link from your latest email "
                              "or message again, and make sure you copied all of it.",
                      show_home=True)
    return render(request, "meeting_error.html", status=400, private=private, page="error",
                  title="That did not work", heading="That did not work",
                  message="Please go back and try again.", show_home=True)


def _probing_page(request: Request) -> Optional[HTMLResponse]:
    """The "too many wrong links" answer for an address that has tried many, else None."""
    if meetings_router.bad_link_limiter.blocked(meetings_router.client_ip(request)):
        return render(request, "meeting_error.html", status=429, private=True, page="error", title="Please wait",
                      heading="Please wait a few minutes", show_home=True,
                      message="Too many links were tried from your connection. Wait a few minutes, then open the "
                              "link from your email again.")
    return None


async def _form(request: Request) -> dict:
    """application/x-www-form-urlencoded body as {name: first value} (no multipart dependency needed)."""
    raw = (await request.body())[:20000].decode("utf-8", errors="replace")
    return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}


# ---------------------------------------------------------------- host form

@router.get("/m/new", response_class=HTMLResponse)
async def new_meeting_page(request: Request):
    return render(request, "meeting_new.html", page="new", title="Set up a meeting",
                  defaults=meetings.meeting_defaults(), video_coming_soon=VIDEO_COMING_SOON,
                  jitsi_available=video.jitsi_configured())


# ---------------------------------------------------------------- invite page

async def _invite(request: Request, db: AsyncSession, slug: str, *, signed_email=None,
                  form_error=None, form_name=None, form_email=None, status=200) -> HTMLResponse:
    try:
        fractal = await meetings.get_by_slug(db, slug)
    except (meetings.MeetingError, TokenConfigError) as exc:
        return error_page(request, exc, private=False)
    view = await meetings.public_view(db, fractal)
    return render(request, "meeting_invite.html", status=status, page="invite", title=view["name"],
                  m=view, utc_text=utc_full(view["start_at"]), start_hm=utc_hm(view["start_at"]),
                  demo=demo_service.page_info(fractal), signed_email=signed_email, form_error=form_error, form_name=form_name, form_email=form_email)


@router.get("/m/{slug}", response_class=HTMLResponse)
async def invite_page(slug: str, request: Request, db: AsyncSession = Depends(get_db)):
    return await _invite(request, db, slug)


@router.post("/m/{slug}/signup", response_class=HTMLResponse)
async def signup_form(slug: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Plain form POST: used when JavaScript is off or slow. Same rules as the JSON API."""
    form = await _form(request)
    email, name = form.get("email", ""), form.get("name", "")
    try:
        fractal = await meetings.get_by_slug(db, slug)
    except (meetings.MeetingError, TokenConfigError) as exc:
        return error_page(request, exc, private=False)
    if meetings.is_demo(fractal):
        return await _demo_signup(request, db, fractal, name)
    if not meetings_router.signup_limiter.allow(meetings_router.client_ip(request)):
        return await _invite(request, db, slug, form_error="Too many tries. Please wait a few minutes.",
                             form_name=name, form_email=email, status=429)
    try:
        await meetings.signup_email(db, fractal, email, name)
    except meetings.Invalid:
        return await _invite(request, db, slug, form_error="That email address does not look right. Please check it.",
                             form_name=name, form_email=email, status=422)
    except meetings.MeetingFull:
        return await _invite(request, db, slug, form_error="This meeting is full, so no more people can sign up.",
                             form_name=name, form_email=email, status=409)
    except meetings.Conflict:
        return await _invite(request, db, slug, form_error="Sign-up is closed for this meeting.",
                             form_name=name, form_email=email, status=409)
    except TokenConfigError as exc:
        return error_page(request, exc, private=False)
    return await _invite(request, db, slug, signed_email=email.strip(), form_name=name)


async def _demo_signup(request: Request, db: AsyncSession, fractal, name: str) -> HTMLResponse:
    """A demo is joined with a name only (the email field, if a form sends one, is ignored and never stored)."""
    from routers import demo_router
    slug = fractal.slug
    if not demo_router.signup_limiter.allow(meetings_router.client_ip(request)):
        return await _invite(request, db, slug, form_error="Too many tries. Please wait a few minutes.", form_name=name, status=429)
    try:
        result = await demo_service.signup_demo(db, fractal, name)
    except meetings.Invalid:
        return await _invite(request, db, slug, form_error="That name is too long. Please use a shorter one.",
                             form_name=name, status=422)
    except meetings.Conflict:
        return await _invite(request, db, slug, form_error="This demo already has a player. Start your own demo from the demo page.",
                             form_name=name, status=409)
    return RedirectResponse(result.me_path, status_code=303, headers={"Referrer-Policy": "no-referrer"})


@router.get("/m/{slug}/event.ics")
async def event_ics(slug: str, db: AsyncSession = Depends(get_db)):
    return await meetings_router.event_ics(slug, db)


# ---------------------------------------------------------------- email link

@router.get("/m/{slug}/verify/{token}", response_class=HTMLResponse)
async def verify_page(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    if (blocked := _probing_page(request)) is not None:
        return blocked
    try:
        result = await meetings.verify_contact(db, token, slug)
    except (meetings.MeetingError, TokenConfigError) as exc:
        meetings_router.note_bad_link(request, exc)
        return error_page(request, exc)
    return render(request, "meeting_verify.html", private=True, page="verify", title="You are in",
                  me_path=result.member_path)


# ---------------------------------------------------------------- personal page

def _me_times(view: dict) -> dict:
    meet, circle = view["meeting"], view.get("circle") or {}
    ends = circle.get("round_ends_at")
    return {
        "start_text": utc_full(meet["start_at"]), "start_hm": utc_hm(meet["start_at"]),
        "opens_text": utc_full(meet["checkin_opens_at"]), "opens_hm": utc_hm(meet["checkin_opens_at"]),
        "ends_text": utc_full(ends), "ends_hm": utc_hm(ends),
    }


@router.get("/m/{slug}/me/{token}", response_class=HTMLResponse)
async def personal_page(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    if (blocked := _probing_page(request)) is not None:
        return blocked
    try:
        fractal = await meetings.get_by_slug(db, slug)
        member = await meetings.member_by_token(db, fractal, token)
        await meetings.auto_verify(db, member)   # opening the link proves the inbox is theirs
        view = await meetings.member_view(db, fractal, member)
    except (meetings.MeetingError, TokenConfigError) as exc:
        meetings_router.note_bad_link(request, exc)
        return error_page(request, exc)
    video_hint = view["meeting"]["video_provider"] != "none" and not VIDEO_COMING_SOON   # the provider really in use
    return render(request, "meeting_me.html", private=True, page="me", title=view["name"],
                  mv=view, token=token, times=_me_times(view), stop_path=meetings.stop_path(fractal, member.user_id), page_data=js_json({"state": view["ui_state"]}),
                  demo=demo_service.page_info(fractal),
                  headers={"Content-Security-Policy": personal_csp(bool(demo_service.page_info(fractal)))},
                  demo_url=DEMO_URL, video_hint=video_hint, jitsi_domain=video.jitsi_domain(), iframe_allow=embed.IFRAME_ALLOW,
                  iframe_sandbox=embed.IFRAME_SANDBOX, iframe_referrer=embed.IFRAME_REFERRER)


async def _check_in_form(slug: str, token: str, action: str, request: Request, db: AsyncSession):
    if (blocked := _probing_page(request)) is not None:
        return blocked
    try:
        fractal = await meetings.get_by_slug(db, slug)
        member = await meetings.member_by_token(db, fractal, token)
    except (meetings.MeetingError, TokenConfigError) as exc:
        meetings_router.note_bad_link(request, exc)
        return error_page(request, exc)
    try:
        await meetings.check_in(db, fractal, member, action)
    except meetings.MeetingError:
        pass  # the page the person lands on shows what is true now (closed, not open yet, ...)
    return RedirectResponse(f"/m/{slug}/me/{token}", status_code=303, headers={"Referrer-Policy": "no-referrer"})


@router.post("/m/{slug}/me/{token}/confirm")
async def confirm_form(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    return await _check_in_form(slug, token, "confirm", request, db)


@router.post("/m/{slug}/me/{token}/decline")
async def decline_form(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    return await _check_in_form(slug, token, "decline", request, db)


# ---------------------------------------------------------------- host page

@router.get("/m/{slug}/host/{token}", response_class=HTMLResponse)
async def host_page(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    if (blocked := _probing_page(request)) is not None:
        return blocked
    try:
        fractal = await meetings.get_by_slug(db, slug)
        meetings.require_host(fractal, token)
        view = await meetings.host_view(db, fractal)
    except (meetings.MeetingError, TokenConfigError) as exc:
        meetings_router.note_bad_link(request, exc)
        return error_page(request, exc)
    cfg = meetings.meeting_config(fractal)
    plan = plan_rounds(view["counts"]["total"], cfg["group_size"]) if view["counts"]["total"] >= 2 else None
    return render(request, "meeting_host.html", private=True, page="host", title=f"Host: {view['name']}",
                  hv=view, token=token, plan={"total_rounds": len(plan)} if plan else None)


# ---------------------------------------------------------------- "stop emails for this meeting"
# The link in every email. A GET only shows the question (mail scanners and link previews open links, so a GET must not
# change anything); the button, or the mail client's own one-click "unsubscribe" (a POST, RFC 8058), does it.

async def _stop_context(slug: str, token: str, request: Request, db: AsyncSession):
    fractal = await meetings.get_by_slug(db, slug)
    user_id = await meetings.user_for_stop_token(db, fractal, token)
    return fractal, user_id


async def _stop_page(request: Request, db: AsyncSession, slug: str, token: str, action: Optional[str]) -> HTMLResponse:
    if (blocked := _probing_page(request)) is not None:
        return blocked
    try:
        fractal, user_id = await _stop_context(slug, token, request, db)
        if action == "stop":
            await meetings.stop_emails(db, fractal, user_id)
        elif action == "resume":
            await meetings.resume_emails(db, fractal.id, user_id)
        stopped = await meetings.emails_stopped(db, fractal.id, user_id)
    except (meetings.MeetingError, TokenConfigError) as exc:
        meetings_router.note_bad_link(request, exc)
        return error_page(request, exc)
    return render(request, "meeting_stop.html", private=True, page="stop", title="Emails for this meeting",
                  meeting_name=fractal.name, stopped=stopped, just_changed=action is not None, stop_path=meetings.stop_path(fractal, user_id))


@router.get("/m/{slug}/stop/{token}", response_class=HTMLResponse)
async def stop_page(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    return await _stop_page(request, db, slug, token, None)


@router.post("/m/{slug}/stop/{token}", response_class=HTMLResponse)
async def stop_emails(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    return await _stop_page(request, db, slug, token, "stop")


@router.post("/m/{slug}/stop/{token}/resume", response_class=HTMLResponse)
async def resume_emails(slug: str, token: str, request: Request, db: AsyncSession = Depends(get_db)):
    return await _stop_page(request, db, slug, token, "resume")
