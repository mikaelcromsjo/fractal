# app/services/video.py
"""Video per Circle: who gets which call, and the token that lets them in.

Providers (`video.provider` in the meeting settings, chosen by the host):

    jitsi   our self-hosted Jitsi (deploy/jitsi). One room per Circle. The room only opens with a JWT that
            this server signs (HS256, secret JITSI_JWT_SECRET) for ONE room, ONE person, until the round
            ends + 15 minutes. No moderator rights, never room "*".
    link    one address the host pasted (their own Zoom/Meet/Jitsi). The same link for every Circle. It is
            only ever shown as a plain outbound link, never embedded in a page.
    none    no video.

Rules that keep this safe (each has a test in tests/test_video.py):
  * the JWT is created per request, for the person whose personal link was used and who is really in that
    Circle (meeting_service.video_join checks this); it is never part of a page that is rendered for anyone,
    never in `member_view`, never logged;
  * a stored `jitsi` choice with no Jitsi configuration on this server quietly becomes `link` (when the host
    also pasted one) or `none`: nothing raises;
  * a pasted link must be https, have a proper public-looking host name and no user name, port, spaces or
    script-ish characters. It is re-checked every time it is shown, so a hand-edited database row cannot
    put `javascript:` in a page.

Time: functions that depend on "now" take `now=None`. No database access here (meeting_service passes
the facts in), so this module can be tested alone.
"""
import base64
import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

from config.settings import settings
from services import tokens

logger = logging.getLogger(__name__)

PROVIDER_NAMES = ("none", "jitsi", "link")
TOKEN_GRACE = timedelta(minutes=15)        # the token outlives the round by this much
READY_TTL = 5.0                            # seconds a "Jitsi is up" answer is reused
READY_TIMEOUT = 3.0
LINK_MAX_LENGTH = 500

CAMERA_HELP = ("Your browser will ask to use the camera and microphone. Press Allow. "
               "No camera? You can still listen and use the chat.")
LINK_HELP = ("This opens your host's call in a new tab. Your browser may ask to use the camera and "
             "microphone: press Allow.")

LINK_HELP_HOST = "The address must start with https:// and be a public web address."
LINK_NOT_HTTPS = "The video link must start with https:// . Please paste the whole address."
LINK_BAD = "That video link does not look right. Please open the call in your browser and copy its address."

_DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?(?::\d{1,5})?$")
_HOST_LABEL = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f\\<>\"'`{}|^]")


class LinkError(ValueError):
    """The pasted link cannot be used. str(error) is a sentence for the host."""


# ---------------------------------------------------------------- configuration

def jitsi_domain() -> str:
    """The configured Jitsi host name (lower case, no scheme), or "" when it is missing or malformed."""
    value = (settings.JITSI_DOMAIN or "").strip().lower()
    return value if value and _DOMAIN_RE.match(value) else ""


def jitsi_configured() -> bool:
    """True only when domain, app id and secret are all set. Everything about Jitsi hangs on this."""
    return bool(jitsi_domain() and (settings.JITSI_APP_ID or "").strip() and settings.JITSI_JWT_SECRET)


def jitsi_origin() -> str:
    return f"https://{jitsi_domain()}" if jitsi_domain() else ""


# ---------------------------------------------------------------- the host-pasted link

def validate_link(value) -> Optional[str]:
    """The pasted call address, cleaned, or None for "no link". Raises LinkError (a sentence) otherwise.

    Any https host is allowed (the host may use Zoom, Meet, Teams, their own Jitsi ...), but only a real
    public-looking name: no IP addresses, no `localhost`, no user:password@, no port, nothing that is not a plain
    web address. It is shown as an ordinary link to click, never loaded into the page."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise LinkError(LINK_BAD)
    value = value.strip()
    if value == "":
        return None
    if len(value) > LINK_MAX_LENGTH or _BAD_CHARS.search(value):
        raise LinkError(LINK_BAD)
    if not value.lower().startswith("https://"):
        raise LinkError(LINK_NOT_HTTPS)
    try:
        parts = urlsplit(value)
        host, port = (parts.hostname or ""), parts.port
    except ValueError:
        raise LinkError(LINK_BAD) from None
    if parts.scheme != "https" or "@" in parts.netloc or parts.username or parts.password:
        raise LinkError(LINK_BAD)
    if port not in (None, 443):
        raise LinkError(LINK_BAD)
    if not host.isascii() or not _valid_public_host(host):
        raise LinkError(LINK_BAD)
    return value


def _valid_public_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa")):
        return False
    labels = host.split(".")
    if len(labels) < 2 or not all(_HOST_LABEL.match(l) for l in labels):
        return False
    if labels[-1].isdigit():          # 1.2.3.4 or 2130706433: an IP address, not a name
        return False
    return True


def safe_link(value) -> Optional[str]:
    """validate_link for templates: the link, or None if it is empty or (no longer) acceptable. Never raises."""
    try:
        return validate_link(value)
    except LinkError:
        return None


# ---------------------------------------------------------------- settings of one meeting

def rounds_cover(rounds, level: int) -> bool:
    """`rounds` is "all" or N = the first N rounds. `level` 0 is the first round. Unreadable values mean "all"."""
    if rounds == "all" or isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        return True               # "all", and anything unreadable: be generous, not silent
    return int(level or 0) < rounds


def applies(video_cfg: Optional[dict], level: int) -> bool:
    """Is video switched on for the round at `level` (0 = the first round), counting what really works on this server?"""
    provider, _ = effective(video_cfg)
    if provider == "none":
        return False
    return rounds_cover((video_cfg or {}).get("rounds", "all"), level)


def effective(video_cfg: Optional[dict]) -> tuple:
    """(provider, link) that is really used for a stored `video` setting.

        jitsi + Jitsi configured  -> ("jitsi", host link or None)   the link is shown as a fallback
        jitsi + not configured    -> ("link", link) if the host pasted a valid link, else ("none", None)
        link  + valid link        -> ("link", link)
        anything else             -> ("none", None)
    """
    cfg = video_cfg or {}
    provider = cfg.get("provider") or "none"
    link = safe_link(cfg.get("link"))
    if provider == "jitsi":
        if jitsi_configured():
            return "jitsi", link
        provider = "link"
    if provider == "link" and link:
        return "link", link
    return "none", None


# ---------------------------------------------------------------- room names and tokens

def room_name(fractal_id: int, level: int, group_id: int) -> str:
    """`f<fractal>-r<level>-c<group>-<8 secret characters>`, only [a-z0-9-]. The same Circle always gets the
    same name (so everybody lands in one room); the last part comes from APP_SECRET, so a neighbouring Circle's
    name cannot be guessed."""
    return f"f{int(fractal_id)}-r{int(level)}-c{int(group_id)}-{tokens.room_tag(fractal_id, level, group_id)}"


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_jwt(room: str, name: str, exp: datetime, *, now: Optional[datetime] = None,
             secret: Optional[str] = None, app_id: Optional[str] = None, domain: Optional[str] = None) -> str:
    """HS256 JWT in the exact shape deploy/jitsi/check-jwt.py:make_token produces and Jitsi accepts.

    iss = aud = JITSI_APP_ID, sub = the Jitsi host name, room = this one lower-case room (never "*"),
    context.user.name = the first name, no moderator claim. Never log the result."""
    if not room or room == "*" or room != room.lower():
        raise ValueError("room must be one exact lower-case name")
    now = now or datetime.now(timezone.utc)
    app_id = app_id or settings.JITSI_APP_ID.strip()
    claims = {
        "iss": app_id,
        "aud": app_id,
        "sub": domain or jitsi_domain(),
        "room": room,
        "iat": int(now.timestamp()),
        "nbf": int(now.timestamp()) - 10,
        "exp": int(exp.timestamp()),
        "context": {"user": {"name": (name or "Guest")[:40]}},
    }
    head = _b64u(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64u(json.dumps(claims, separators=(",", ":")).encode())
    key = (secret if secret is not None else settings.JITSI_JWT_SECRET).encode()
    sig = _b64u(hmac.new(key, f"{head}.{body}".encode(), hashlib.sha256).digest())
    return f"{head}.{body}.{sig}"


# ---------------------------------------------------------------- providers

@dataclass(frozen=True)
class CircleCtx:
    """Plain facts about one person's Circle. meeting_service fills it after checking who the person is."""
    fractal_id: int
    level: int
    group_id: int
    round_ends_at: Optional[datetime]
    first_name: str = "Guest"
    link: Optional[str] = None


class VideoProvider:
    name = "none"

    def available(self) -> bool:
        return True

    def room_for(self, ctx: CircleCtx, now: Optional[datetime] = None) -> Dict[str, Any]:
        """{provider, room, url, jwt, domain}. `jwt` exists only for a provider that signs tokens."""
        return {"provider": self.name, "room": None, "url": None, "jwt": None, "domain": None}


class NoneProvider(VideoProvider):
    name = "none"


class LinkProvider(VideoProvider):
    name = "link"

    def room_for(self, ctx, now=None):
        return {"provider": "link", "room": None, "url": safe_link(ctx.link), "jwt": None, "domain": None}


class JitsiProvider(VideoProvider):
    name = "jitsi"

    def available(self) -> bool:
        return jitsi_configured()

    def room_for(self, ctx, now=None):
        if not self.available():
            raise RuntimeError("Jitsi is not configured")
        now = now or datetime.now(timezone.utc)
        room = room_name(ctx.fractal_id, ctx.level, ctx.group_id)
        ends = ctx.round_ends_at or now
        token = make_jwt(room, ctx.first_name, ends + TOKEN_GRACE, now=now)
        domain = jitsi_domain()
        return {"provider": "jitsi", "room": room, "domain": domain, "jwt": token,
                "url": f"https://{domain}/{room}?jwt={token}"}


PROVIDERS = {p.name: p for p in (NoneProvider(), LinkProvider(), JitsiProvider())}


def room_for(video_cfg: Optional[dict], ctx: CircleCtx, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The call for one person: the effective provider's answer (see `effective` for the fallbacks)."""
    provider, link = effective(video_cfg)
    if link and not ctx.link:
        ctx = CircleCtx(ctx.fractal_id, ctx.level, ctx.group_id, ctx.round_ends_at, ctx.first_name, link)
    return PROVIDERS[provider].room_for(ctx, now)


def token_still_useful(ctx: CircleCtx, now: Optional[datetime] = None) -> bool:
    """False once a token would already be expired (the round ended more than 15 minutes ago)."""
    now = now or datetime.now(timezone.utc)
    return ctx.round_ends_at is None or ctx.round_ends_at + TOKEN_GRACE > now


# ---------------------------------------------------------------- is Jitsi up?

_ready_cache: Dict[str, tuple] = {}


def reset_ready_cache() -> None:
    _ready_cache.clear()


async def _http_status(url: str, timeout: float) -> int:
    import httpx
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        return (await client.get(url)).status_code


async def ready(base_url: Optional[str] = None, *, clock: Callable[[], float] = time.monotonic,
                fetch: Optional[Callable] = None) -> bool:
    """Is the Jitsi web page answering? One `GET https://<domain>/` (3 s timeout), answer reused for 5 s.
    True only on HTTP 200. While the stack is stopped nginx answers 502 (or nothing): False. Never raises.
    `base_url` and `fetch` exist for tests (a stub server)."""
    base = base_url or jitsi_origin()
    if not base:
        return False
    now = clock()
    cached = _ready_cache.get(base)
    if cached and now - cached[0] < READY_TTL:
        return cached[1]
    try:
        status = await (fetch or _http_status)(base + "/", READY_TIMEOUT)
        ok = status == 200
    except Exception as exc:  # noqa: BLE001 - connection refused, DNS, timeout, TLS: all just "not ready"
        logger.info("jitsi readiness check failed: %s", type(exc).__name__)
        ok = False
    _ready_cache[base] = (now, ok)
    return ok


# ---------------------------------------------------------------- what the personal page is told

def view_block(video_cfg: Optional[dict], level: Optional[int], *, in_circle: bool, room: Optional[str] = None,
               is_ready: Optional[bool] = None) -> dict:
    """The `video` part of member_view. NEVER holds a JWT (the page may be cached, logged or forwarded):
    the person gets one by pressing the button (POST .../me/<token>/video).

        enabled    video applies to this person right now
        provider   jitsi | link | none (the one really used)
        room       the Circle's room name (jitsi only)
        ready      Jitsi answers (jitsi only; None = not asked)
        join_url   a plain call address that needs no token (link provider), else None
        link       the host's pasted address, if any (the fallback shown after 90 s of waiting for Jitsi)
        link_host  its host name, so the page can say where the link goes
        help       what to say about camera and microphone, in plain words
    """
    provider, link = effective(video_cfg)
    on = bool(in_circle and level is not None and applies(video_cfg, level))
    if not on:
        return {"enabled": False, "provider": "none", "room": None, "ready": None, "join_url": None,
                "link": None, "link_host": "", "help": ""}
    return {
        "enabled": True,
        "provider": provider,
        "room": room if provider == "jitsi" else None,
        "ready": is_ready if provider == "jitsi" else None,
        "join_url": link if provider == "link" else None,
        "link": link,
        "link_host": (urlsplit(link).hostname or "") if link else "",
        "help": CAMERA_HELP if provider == "jitsi" else LINK_HELP,
    }
