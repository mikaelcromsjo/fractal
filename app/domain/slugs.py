# app/domain/slugs.py
"""Public meeting ids: short, random, easy to read out loud and type."""
import secrets

# lowercase letters and digits without the look-alikes 0/o, 1/l/i
SLUG_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
SLUG_LENGTH = 8


def generate_slug() -> str:
    return "".join(secrets.choice(SLUG_ALPHABET) for _ in range(SLUG_LENGTH))


def looks_like_slug(value: str) -> bool:
    """Cheap shape check, so route handlers can reject junk before touching the DB."""
    return (
        isinstance(value, str)
        and len(value) == SLUG_LENGTH
        and all(c in SLUG_ALPHABET for c in value)
    )
