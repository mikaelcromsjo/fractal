"""Signed links: deterministic, tamper-proof, and loud when APP_SECRET is missing."""
import re

import pytest

from config.settings import settings
from services import tokens


def test_tokens_are_deterministic_urlsafe_and_long_enough():
    t = tokens.host_token(7)
    assert t == tokens.host_token(7)
    assert len(t) >= 22
    assert re.fullmatch(r"[A-Za-z0-9_-]+", t)


def test_host_and_member_tokens_differ_by_kind_and_id():
    assert tokens.host_token(5) != tokens.member_token(5)
    assert tokens.member_token(5) != tokens.member_token(6)
    assert not tokens.check_member_token(5, tokens.host_token(5))
    assert not tokens.check_host_token(5, tokens.member_token(5))


def test_valid_tokens_pass():
    assert tokens.check_host_token(3, tokens.host_token(3))
    assert tokens.check_member_token(9, tokens.member_token(9))


@pytest.mark.parametrize("mutate", [
    lambda t: t[:-1] + ("A" if t[-1] != "A" else "B"),   # one character changed
    lambda t: t[:-1],                                     # truncated
    lambda t: t + "x",                                    # extended
    lambda t: t.swapcase(),
    lambda t: "",
    lambda t: None,
    lambda t: 12345,
])
def test_tampered_tokens_are_rejected(mutate):
    assert not tokens.check_host_token(1, mutate(tokens.host_token(1)))
    assert not tokens.check_member_token(1, mutate(tokens.member_token(1)))


def test_token_of_another_id_is_rejected():
    assert not tokens.check_member_token(2, tokens.member_token(1))


def test_secret_change_invalidates_tokens(monkeypatch):
    old = tokens.host_token(1)
    monkeypatch.setattr(settings, "APP_SECRET", "another-secret")
    assert not tokens.check_host_token(1, old)


def test_verify_token_carries_contact_id_and_binds_the_address():
    t = tokens.verify_token(42, "a@example.com")
    assert tokens.parse_verify_token(t) == 42
    assert tokens.check_verify_token(42, "a@example.com", t)
    assert not tokens.check_verify_token(42, "b@example.com", t)   # address changed
    assert not tokens.check_verify_token(43, "a@example.com", t)
    for junk in ("", "abc", "x.y", None, 5, "-1.abc", "99999999999999999999.abc"):
        assert tokens.parse_verify_token(junk) is None


def test_missing_secret_outside_development_raises_a_clear_error(monkeypatch):
    monkeypatch.setattr(settings, "APP_SECRET", "")
    monkeypatch.setattr(settings, "ENV", "production")
    for call in (lambda: tokens.host_token(1), lambda: tokens.member_token(1),
                 lambda: tokens.check_host_token(1, "x"), lambda: tokens.verify_token(1, "a@b.co")):
        with pytest.raises(tokens.TokenConfigError, match="APP_SECRET"):
            call()


def test_missing_secret_in_development_uses_a_random_process_secret(monkeypatch):
    monkeypatch.setattr(settings, "APP_SECRET", "")
    monkeypatch.setattr(settings, "ENV", "development")
    monkeypatch.setattr(tokens, "_process_secret", None)
    t = tokens.host_token(1)
    assert tokens.check_host_token(1, t)
    assert t != tokens.host_token(2)
