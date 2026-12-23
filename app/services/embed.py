# app/services/embed.py
"""Opening video / live stream: turn a pasted address into a safe embed address.

Pure functions, no I/O. The rules:

  * only https addresses on an allow-list of exact host names (YouTube, Vimeo). No suffix
    matching, so "youtube.com.evil.io" and "notyoutube.com" are refused;
  * no user name/password in the address ("https://youtube.com@evil.io"), no odd ports,
    no non-ASCII host names (look-alike letters), no backslashes, spaces or control characters;
  * only the video id (and Vimeo's private "hash") is taken from the address. The embed address
    is BUILT from those validated pieces, nothing else from the pasted text is copied, so a
    hostile query string cannot reach the iframe;
  * the embed uses youtube-nocookie.com; for a recorded video a start offset is added so late
    arrivals join in the middle; a live stream is never given an offset.

`parse_video_url` is what the host form calls at create time (EmbedError has a message meant for
people). `embed_url` / `watch_url` are what the personal page calls every time it renders: the stored
address is parsed again then, so a hand-edited database value cannot produce a hostile iframe.
"""
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

MAX_URL_LENGTH = 500
MAX_OFFSET_SECONDS = 6 * 3600       # a start offset past six hours is nonsense: ignore it

YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
                           "www.youtube-nocookie.com", "youtube-nocookie.com"})
VIMEO_HOSTS = frozenset({"vimeo.com", "www.vimeo.com", "player.vimeo.com"})
ALLOWED_HOSTS = YOUTUBE_HOSTS | VIMEO_HOSTS

# Origins the personal page may frame (Content-Security-Policy frame-src).
FRAME_ORIGINS = ("https://www.youtube-nocookie.com", "https://player.vimeo.com", "https://vimeo.com")
# iframe attributes (one place, so the template and the tests agree)
IFRAME_ALLOW = "autoplay; fullscreen; picture-in-picture; encrypted-media"
IFRAME_SANDBOX = "allow-scripts allow-same-origin allow-presentation allow-popups allow-popups-to-escape-sandbox"
IFRAME_REFERRER = "strict-origin-when-cross-origin"   # YouTube refuses to play without a referrer; origin only, never the page path

KINDS = ("recorded", "live")

_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIMEO_ID = re.compile(r"^[0-9]{1,12}$")
_VIMEO_HASH = re.compile(r"^[0-9a-f]{6,20}$")
_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f\\<>\"'`]")

NOT_SUPPORTED = ("We can only show YouTube or Vimeo videos. Please paste the web address of the video or live "
                 "stream from youtube.com, youtu.be or vimeo.com.")
NOT_A_VIDEO = ("That address does not point to one specific video. Please open the video or live stream "
               "itself and copy its address from the browser.")


class EmbedError(ValueError):
    """The pasted address cannot be used. str(error) is a sentence for the host."""


@dataclass(frozen=True)
class Video:
    provider: str               # "youtube" | "vimeo"
    video_id: str
    private_hash: Optional[str] = None   # Vimeo unlisted videos
    vimeo_event: bool = False            # vimeo.com/event/<id> (Vimeo live event)


def _path_parts(path: str):
    return [p for p in path.split("/") if p]


def parse_video_url(raw) -> Video:
    """Validate a pasted address and return what it points to. Raises EmbedError."""
    if not isinstance(raw, str):
        raise EmbedError(NOT_SUPPORTED)
    value = raw.strip()
    if not value or len(value) > MAX_URL_LENGTH or _BAD_CHARS.search(value):
        raise EmbedError(NOT_SUPPORTED)
    if not value.lower().startswith("https://"):
        raise EmbedError("The video address must start with https://")
    try:
        parts = urlsplit(value)
        port = parts.port           # raises ValueError for a bad port
        host = parts.hostname
    except ValueError:
        raise EmbedError(NOT_SUPPORTED) from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise EmbedError(NOT_SUPPORTED)
    if port not in (None, 443) or not host:
        raise EmbedError(NOT_SUPPORTED)
    try:
        host.encode("ascii")
    except UnicodeEncodeError:
        raise EmbedError(NOT_SUPPORTED) from None
    host = host.lower().rstrip(".")
    if host not in ALLOWED_HOSTS:
        raise EmbedError(NOT_SUPPORTED)
    segments = _path_parts(parts.path)
    query = _query(parts.query)
    if host in YOUTUBE_HOSTS:
        return _parse_youtube(host, segments, query)
    return _parse_vimeo(host, segments, query)


def _query(qs: str) -> dict:
    out = {}
    for pair in qs.split("&"):
        if "=" in pair:
            key, _, val = pair.partition("=")
            out.setdefault(key, val)
    return out


def _youtube(video_id: str) -> Video:
    if not _YT_ID.match(video_id or ""):
        raise EmbedError(NOT_A_VIDEO)
    return Video("youtube", video_id)


def _parse_youtube(host: str, segments: list, query: dict) -> Video:
    if host == "youtu.be":
        return _youtube(segments[0] if segments else "")
    first = segments[0] if segments else ""
    if first == "watch":
        return _youtube(query.get("v", ""))
    if first in ("shorts", "live", "embed", "v") and len(segments) >= 2:
        return _youtube(segments[1])
    raise EmbedError(NOT_A_VIDEO)


def _parse_vimeo(host: str, segments: list, query: dict) -> Video:
    if host == "player.vimeo.com":
        if len(segments) >= 2 and segments[0] == "video" and _VIMEO_ID.match(segments[1]):
            return Video("vimeo", segments[1], _hash(query.get("h")))
        raise EmbedError(NOT_A_VIDEO)
    if len(segments) >= 2 and segments[0] == "event" and _VIMEO_ID.match(segments[1]):
        return Video("vimeo", segments[1], None, vimeo_event=True)
    # vimeo.com/<id>, vimeo.com/<id>/<hash>, vimeo.com/channels/<name>/<id>
    ids = [i for i, seg in enumerate(segments) if _VIMEO_ID.match(seg)]
    if ids and (ids[0] == 0 or (ids[0] == 2 and segments[0] == "channels")):
        i = ids[0]
        private = segments[i + 1] if len(segments) > i + 1 else query.get("h")
        return Video("vimeo", segments[i], _hash(private))
    raise EmbedError(NOT_A_VIDEO)


def _hash(value) -> Optional[str]:
    return value if isinstance(value, str) and _VIMEO_HASH.match(value) else None


def embed_url(video: Video, kind: str = "recorded", offset_seconds: float = 0, autoplay: bool = True) -> str:
    """The address for the iframe's src. `offset_seconds` (seconds since the opening began) is used
    only for kind "recorded"; a live stream always starts at the live edge."""
    offset = 0
    if kind == "recorded":
        offset = int(max(0, min(float(offset_seconds or 0), MAX_OFFSET_SECONDS)))
    auto = 1 if autoplay else 0
    if video.provider == "youtube":
        params = [f"autoplay={auto}", "rel=0", "playsinline=1", "modestbranding=1"]
        if offset:
            params.append(f"start={offset}")
        return f"https://www.youtube-nocookie.com/embed/{video.video_id}?" + "&".join(params)
    if video.vimeo_event:
        return f"https://vimeo.com/event/{video.video_id}/embed"
    params = [f"autoplay={auto}", "playsinline=1", "dnt=1"]
    if video.private_hash:
        params.insert(0, f"h={video.private_hash}")
    url = f"https://player.vimeo.com/video/{video.video_id}?" + "&".join(params)
    if offset:
        url += f"#t={offset}s"
    return url


def watch_url(video: Video) -> str:
    """The normal viewing page, for the "open in a new tab" fallback link."""
    if video.provider == "youtube":
        return f"https://www.youtube.com/watch?v={video.video_id}"
    if video.vimeo_event:
        return f"https://vimeo.com/event/{video.video_id}"
    suffix = f"/{video.private_hash}" if video.private_hash else ""
    return f"https://vimeo.com/{video.video_id}{suffix}"


def csp_frame_src() -> str:
    """Value of the Content-Security-Policy header for pages that show the opening."""
    return "frame-src " + " ".join(FRAME_ORIGINS)


def safe_embed(url, kind: str = "recorded", offset_seconds: float = 0) -> Optional[dict]:
    """For templates: {src, watch_url, provider, kind} for a stored address, or None if it is not
    (or no longer) acceptable. Never raises."""
    try:
        video = parse_video_url(url)
    except EmbedError:
        return None
    kind = kind if kind in KINDS else "recorded"
    return {"src": embed_url(video, kind, offset_seconds), "watch_url": watch_url(video),
            "provider": video.provider, "kind": kind}
