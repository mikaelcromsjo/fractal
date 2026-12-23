# app/services/logredact.py
"""Keep personal-link tokens out of the access log.

Host, attendee and verify links carry a secret in the URL (/m/<slug>/me/<token>). uvicorn's
access log prints the request path, so a filter on that logger blanks the token part.
"""
import logging
import re

_TOKEN_PATH = re.compile(r"(/(?:me|host|verify|stop)/)[A-Za-z0-9._~-]{12,}")


def redact(text: str) -> str:
    return _TOKEN_PATH.sub(r"\1<token>", text)


class RedactTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(redact(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        return True


def install() -> None:
    """Idempotent. Attach to the access logger and to the root logger's handlers' source (uvicorn.error)."""
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        logger = logging.getLogger(name)
        if not any(isinstance(f, RedactTokens) for f in logger.filters):
            logger.addFilter(RedactTokens())
