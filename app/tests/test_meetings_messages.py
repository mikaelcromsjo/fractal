"""Message templates, email building, address checks."""
import email as email_lib
from email import policy

import pytest

from services import messages
from services.notify import build_email, normalize_email

FULL_CTX = {
    "name": "Town hall", "description": "About the park", "first_name": "Ann",
    "start_utc": "Wednesday 10 March 2027, 18:00 UTC", "invite_url": "https://x.example/m/abcd2345",
    "ics_url": "https://x.example/api/v1/meetings/abcd2345/event.ics",
    "personal_url": "https://x.example/m/abcd2345/me/TOKEN", "host_url": "https://x.example/m/abcd2345/host/TOKEN",
    "verify_url": "https://x.example/api/v1/meetings/verify/1.TOKEN", "checkin_minutes": 60,
    "checkin_closes_utc": "Wednesday 10 March 2027, 18:05 UTC", "circle": "You are in Circle 1 of 2, with Bo.",
    "round_end_utc": "Wednesday 10 March 2027, 19:00 UTC", "confirmed_count": 3, "min_participants": 4,
    "message": "See you soon",
}


@pytest.mark.parametrize("event", sorted(messages.EVENTS))
def test_every_event_renders_with_full_context(event):
    m = messages.render(event, FULL_CTX)
    assert m.subject and "{" not in m.subject
    assert "{" not in m.text and "{" not in m.html
    assert "Town hall" in m.subject or event == "host_message" or "Town hall" in m.text


def test_expected_events_exist():
    for event in ("signup_confirm", "reminder_2w", "reminder_3d", "reminder_1d", "checkin_open", "started",
                  "postponed", "cancelled", "host_created"):
        assert event in messages.EVENTS


def test_attendee_mails_carry_personal_link_start_and_calendar_link():
    for event in ("signup_confirm", "reminder_2w", "reminder_3d", "reminder_1d", "checkin_open"):
        m = messages.render(event, FULL_CTX)
        assert FULL_CTX["personal_url"] in m.text
    for event in ("signup_confirm", "reminder_1d"):
        m = messages.render(event, FULL_CTX)
        assert "18:00 UTC" in m.text and FULL_CTX["invite_url"] in m.text and FULL_CTX["ics_url"] in m.text


def test_html_escapes_user_text():
    ctx = {**FULL_CTX, "name": "<script>alert(1)</script>", "description": '"><img src=x onerror=alert(2)>',
           "first_name": "<b>Eve</b>", "message": "a<b>c</b>\nline2"}
    for event in messages.EVENTS:
        m = messages.render(event, ctx)
        assert "<script>" not in m.html and "<img" not in m.html and "<b>" not in m.html
    m = messages.render("signup_confirm", ctx)
    assert "&lt;script&gt;" in m.html
    assert "<script>" in m.text  # plain text is not HTML: left as typed
    assert "<br>" in messages.render("host_message", ctx).html  # newlines become line breaks, nothing else


def test_subject_is_one_line_even_for_hostile_names():
    ctx = {**FULL_CTX, "name": "Hi\r\nBcc: victim@example.com\nX: y"}
    for event in messages.EVENTS:
        subject = messages.render(event, ctx).subject
        assert "\r" not in subject and "\n" not in subject


def test_paragraphs_with_missing_values_are_left_out():
    ctx = {k: v for k, v in FULL_CTX.items() if k not in ("verify_url", "description")}
    m = messages.render("signup_confirm", ctx)
    assert "confirm your email" not in m.text
    assert "You are signed up" in m.text


def test_unknown_event_is_an_error():
    with pytest.raises(ValueError):
        messages.render("nope", FULL_CTX)


@pytest.mark.parametrize("raw,expected", [
    ("Ann@Example.COM ", "ann@example.com"),
    ("a@b.co", "a@b.co"),
    ("a@b", None), ("", None), ("no at sign", None), ("a b@example.com", None),
    ("a@example.com\nBcc: x@y.zz", None), ("a@example.com\r\n", "a@example.com"),
    ("<a@example.com>", None), ("a@example.com,b@example.com", None), ('"a"@example.com', None),
    (None, None), (123, None), ("a" * 300 + "@example.com", None),
])
def test_normalize_email(raw, expected):
    assert normalize_email(raw) == expected


def test_build_email_has_text_and_html_and_one_subject():
    m = messages.render("reminder_1d", {**FULL_CTX, "name": "Evil\r\nBcc: v@example.com"})
    parsed = email_lib.message_from_bytes(build_email(m, "ann@example.com").as_bytes(), policy=policy.default)
    assert parsed["To"] == "ann@example.com"
    assert parsed["Bcc"] is None
    assert len(parsed.get_all("Subject")) == 1 and "\n" not in parsed["Subject"]
    assert parsed.get_body(("plain",)) and parsed.get_body(("html",))


def test_build_email_refuses_header_injection_in_the_address():
    m = messages.render("reminder_1d", FULL_CTX)
    for bad in ("a@example.com\r\nBcc: x@y.zz", "a@example.com, b@example.com", "no-at-sign"):
        with pytest.raises(ValueError):
            build_email(m, bad)
