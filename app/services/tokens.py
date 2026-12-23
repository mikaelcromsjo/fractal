# app/services/tokens.py
"""Signed links without passwords.

Everything is an HMAC-SHA256 of a short label under APP_SECRET, url-safe base64,
truncated to TOKEN_LENGTH chars (about 190 bits):

    host token    = hmac("host:" + fractal_id)             /m/<slug>/host/<token>
    member token  = hmac("member:" + fractal_member_id)    /m/<slug>/me/<token>
    stop token    = "<user_id>.<hmac("stop:" + fractal_id + ":" + user_id)>"   /m/<slug>/stop/<token>
    verify token  = "<contact_id>.<hmac("verify:" + contact_id + ":" + address)>"
                    (carries the contact id because the verify link has no slug;
                    changing the address invalidates the link)

Tokens are never stored: they are recomputed and compared with
hmac.compare_digest. Never log a token.
"""
import base64
import hashlib
import hmac
import logging
import os
from typing import Optional

from config.settings import settings

logger = logging.getLogger(__name__)

TOKEN_LENGTH = 32

_process_secret: Optional[bytes] = None


class TokenConfigError(RuntimeError):
    """APP_SECRET is missing where it is required."""


def _secret() -> bytes:
    """APP_SECRET, read at call time. Empty is an error outside development; in
    development a random per-process secret is used (links stop working after a
    restart, which is loud enough, and nothing guessable is ever signed)."""
    global _process_secret
    value = settings.APP_SECRET
    if value:
        return value.encode("utf-8")
    if (settings.ENV or "").lower() != "development":
        raise TokenConfigError(
            "APP_SECRET is not set. Set APP_SECRET in the environment of the app "
            "before using meeting links (ENV=%s)." % settings.ENV
        )
    if _process_secret is None:
        _process_secret = os.urandom(32)
        logger.warning("APP_SECRET is empty: using a temporary secret for this process (development only)")
    return _process_secret


def _mac(label: str) -> str:
    digest = hmac.new(_secret(), label.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")[:TOKEN_LENGTH]


def _same(expected: str, given) -> bool:
    if not isinstance(given, str):
        return False
    return hmac.compare_digest(expected.encode("utf-8"), given.encode("utf-8"))


def host_token(fractal_id: int) -> str:
    return _mac(f"host:{int(fractal_id)}")


def member_token(member_id: int) -> str:
    return _mac(f"member:{int(member_id)}")


def check_host_token(fractal_id: int, token) -> bool:
    return _same(host_token(fractal_id), token)


def check_member_token(member_id: int, token) -> bool:
    return _same(member_token(member_id), token)


def verify_token(contact_id: int, address: str) -> str:
    return f"{int(contact_id)}.{_mac(f'verify:{int(contact_id)}:{address}')}"


def parse_verify_token(token) -> Optional[int]:
    """The contact id inside a verify token, or None if it is not shaped like one.
    The signature is NOT checked here; call check_verify_token with the address."""
    if not isinstance(token, str) or "." not in token:
        return None
    head = token.split(".", 1)[0]
    return int(head) if head.isdigit() and len(head) < 12 else None


def check_verify_token(contact_id: int, address: str, token) -> bool:
    return _same(verify_token(contact_id, address), token)


def stop_token(fractal_id: int, user_id: int) -> str:
    """The "stop emails for this meeting" link in every mail: /m/<slug>/stop/<user_id>.<mac>."""
    return f"{int(user_id)}.{_mac(f'stop:{int(fractal_id)}:{int(user_id)}')}"


def parse_stop_token(token) -> Optional[int]:
    """The user id inside a stop token, or None if it is not shaped like one (signature NOT checked)."""
    if not isinstance(token, str) or "." not in token:
        return None
    head = token.split(".", 1)[0]
    return int(head) if head.isdigit() and len(head) < 12 else None


def check_stop_token(fractal_id: int, user_id: int, token) -> bool:
    return _same(stop_token(fractal_id, user_id), token)


def room_tag(fractal_id: int, level: int, group_id: int) -> str:
    """8 characters [a-z2-7] that make a video room name unguessable (40 bits). Lower case on
    purpose: Jitsi lower-cases room names, and the JWT `room` claim must equal the room exactly."""
    digest = hmac.new(_secret(), f"room:{int(fractal_id)}:{int(level)}:{int(group_id)}".encode("utf-8"),
                      hashlib.sha256).digest()
    return base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:8]
