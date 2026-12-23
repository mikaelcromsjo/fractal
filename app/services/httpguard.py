# app/services/httpguard.py
"""Safety net for the meeting surface (/m/*, /api/v1/meetings/*, /api/v1/guidance/*, /static/meeting*, /static/demo*, /static/puppet/).

A small ASGI middleware, so it also covers responses the pages do not build themselves
(404 for a path no route knows, 422 validation errors, JSON errors, static files):

  * every response gets `X-Content-Type-Options: nosniff` and `Referrer-Policy: no-referrer`
    (unless the page already chose its own);
  * the demo's static files (/static/puppet/, /static/demo/, /static/demo_*) get a long `Cache-Control` (see static_cache_control);
  * a response under a path that carries a secret (/me/, /host/, /verify/, /stop/) gets
    `Cache-Control: no-store`;
  * an HTML or JSON response with no Content-Security-Policy gets a locked-down one
    (nothing may load, nothing may frame it). The real pages set their own in routers/meeting_pages.py;
  * a request body larger than MAX_BODY bytes is refused with 413 before the app reads it
    (by Content-Length, or while streaming when there is none). Nginx already limits this in production,
    but the container also listens on a port of its own.

Old routes (/api/v1/fractals/*, /app, /) are not touched.
"""
import json
import re
from typing import Optional

MAX_BODY = 64 * 1024  # the biggest legitimate body is a host message (5000 chars) or a create form

_GUARDED = re.compile(r"^/(?:m(?:/|$)|demo(?:/|$)|api/v1/meetings(?:/|$)|api/v1/guidance(?:/|$)|api/v1/demo(?:/|$)|static/(?:meeting|demo|puppet/))")
_SECRET_PATH = re.compile(r"/(?:me|host|verify|stop)/|^/api/v1/demo/[^/]+/[^/]+")
_STRICT_CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
_PAGE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
             "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


# How long browsers may keep the demo's static files. The pack of the puppet (about 1.6 MB) and the narration are fetched
# once per visitor; their names carry no version (the player builds the pack's URLs), so the pack gets a week; files that
# are asked for with ?v=<changes when the file changes> may be kept for good.
_WEEK = "public, max-age=604800"
_FOREVER = "public, max-age=31536000, immutable"


def static_cache_control(path: str, query: bytes = b"", status: int = 200) -> Optional[str]:
    """Cache-Control for the demo's static files (only for a successful answer), or None for any other path."""
    if status not in (200, 206, 304):
        return None
    versioned = b"v=" in query
    if path.startswith("/static/puppet/"):
        return _FOREVER if versioned else _WEEK
    if path.startswith("/static/demo/") or re.match(r"^/static/demo[._]", path):
        return _FOREVER if versioned else "public, max-age=3600"
    return None


class MeetingHeadersMiddleware:
    def __init__(self, app, max_body: int = MAX_BODY):
        self.app = app
        self.max_body = max_body

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not _GUARDED.match(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        declared = headers.get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.max_body):
            await self._too_large(send, path)
            return

        if declared is None and scope.get("method") in ("POST", "PUT", "PATCH", "DELETE"):
            # No Content-Length (chunked): read the body here, up to the limit, then hand it on unchanged.
            chunks, total, more = [], 0, True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    break
                chunks.append(message)
                total += len(message.get("body", b""))
                if total > self.max_body:
                    await self._too_large(send, path)
                    return
                more = message.get("more_body", False)
            replay = iter(chunks)

            async def receive():  # noqa: F811 (replaces the parameter on purpose)
                try:
                    return next(replay)
                except StopIteration:
                    return {"type": "http.disconnect"}

        async def guarded_send(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": self._headers(path, message.get("headers", []), scope.get("query_string", b""),
                                                               message.get("status", 200))}
            await send(message)

        await self.app(scope, receive, guarded_send)

    def _headers(self, path: str, raw: list, query: bytes = b"", status: int = 200) -> list:
        have = {k.lower() for k, _ in raw}
        out = list(raw)

        def add(name: bytes, value: str):
            if name not in have:
                out.append((name, value.encode("latin-1")))

        add(b"x-content-type-options", "nosniff")
        add(b"referrer-policy", "no-referrer")
        if _SECRET_PATH.search(path):
            add(b"cache-control", "no-store")
        elif (cache := static_cache_control(path, query, status)) is not None:
            add(b"cache-control", cache)
        content_type = next((v for k, v in raw if k.lower() == b"content-type"), b"").decode("latin-1").lower()
        if b"content-security-policy" not in have:
            if content_type.startswith("text/html"):
                add(b"content-security-policy", _PAGE_CSP)
                add(b"x-frame-options", "DENY")
            elif content_type.startswith("application/json"):
                add(b"content-security-policy", _STRICT_CSP)
        return out

    async def _too_large(self, send, path: str):
        body = json.dumps({"detail": {"code": "too_large", "message": "That request is too big."}}).encode()
        await send({"type": "http.response.start", "status": 413, "headers": self._headers(path, [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())])})
        await send({"type": "http.response.body", "body": body})
