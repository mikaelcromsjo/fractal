# app/services/messages.py
"""All text the meeting flow sends to people, in one place (English; to translate,
change this file only).

Each event is an EventSpec: a subject and a list of paragraphs with {placeholders}.
`render(event, ctx)` builds the plain-text body, the HTML body and the subject from
the same paragraphs, so they cannot drift apart:

  * a paragraph whose placeholders are not all filled in is left out;
  * in HTML every value is escaped (names and descriptions are user input) and
    values for keys ending in `_url` become links;
  * in the subject every value is flattened to one line (no CR/LF: header injection).

ctx keys used by the templates (all optional; build them in meeting_service):
  name, description, first_name, start_utc, invite_url, ics_url, personal_url,
  host_url, verify_url, checkin_minutes, checkin_closes_utc, circle, round_end_utc,
  confirmed_count, min_participants, message, opening_minutes, person_name, circle_number
"""
import re
from dataclasses import dataclass
from html import escape
from string import Formatter
from typing import Dict, Optional, Tuple

_FORMATTER = Formatter()
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")  # keeps \t and \n
_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Message:
    event: str
    subject: str
    text: str
    html: str
    link: Optional[str] = None        # main call-to-action (also used for a Telegram button)
    link_label: Optional[str] = None
    stop_url: Optional[str] = None    # "stop emails for this meeting" (email footer + List-Unsubscribe header)

    def email_text(self) -> str:
        """The plain-text email body: the message, then the way to stop these emails."""
        if not self.stop_url:
            return self.text
        return f"{self.text}\n--\n{STOP_TEXT} {_clean(self.stop_url)}\n"

    def email_html(self) -> str:
        if not self.stop_url:
            return self.html
        safe = escape(_clean(self.stop_url), quote=True)
        footer = (f'<p style="font-size:13px;color:#666;margin-top:24px">{STOP_TEXT} '
                  f'<a href="{safe}">{safe}</a></p>')
        return self.html.replace("</body>", footer + "\n</body>")


@dataclass(frozen=True)
class EventSpec:
    subject: str
    paragraphs: Tuple[str, ...]
    link_key: Optional[str] = None
    link_label: str = "Open"
    # False for the one mail that must reach an address before it is verified
    # (signup_confirm) and for mail to the host, who typed their own address.
    verified_only: bool = True


STOP_TEXT = "Stop emails for this meeting:"

_WHEN = (
    "It starts {start_utc}.",
    "See the time in your own timezone: {invite_url}",
    "Add it to your calendar: {ics_url}",
)
_PERSONAL = ("Your personal link (keep it private, it is how we know it is you): {personal_url}",)

EVENTS: Dict[str, EventSpec] = {
    "signup_confirm": EventSpec(
        subject="You are signed up: {name}",
        paragraphs=(
            "Hi {first_name},",
            "You are signed up for \"{name}\".",
            "{description}",
            "Please confirm your email so we can send you reminders: {verify_url}",
            *_WHEN,
            *_PERSONAL,
            "What happens next: we remind you before it starts. In the last {checkin_minutes} minutes "
            "before the start, a check-in button opens on your personal page. Only people who check in "
            "are put into Circles, so remember to press it.",
        ),
        link_key="personal_url", link_label="Open my page", verified_only=False,
    ),
    "email_added": EventSpec(
        subject="Confirm your email: {name}",
        paragraphs=(
            "Hi {first_name},",
            "You added this email address for \"{name}\". Please confirm it so we can send you reminders: {verify_url}",
            *_WHEN,
            *_PERSONAL,
            "If you did not do this, you can ignore this mail.",
        ),
        link_key="verify_url", link_label="Confirm my email", verified_only=False,
    ),
    "reminder_2w": EventSpec(
        subject="In two weeks: {name}",
        paragraphs=("Hi {first_name},", "\"{name}\" is in two weeks.", *_WHEN, *_PERSONAL,
                    "Cannot make it? Open your personal page and tell us."),
        link_key="personal_url", link_label="Open my page",
    ),
    "reminder_3d": EventSpec(
        subject="In three days: {name}",
        paragraphs=("Hi {first_name},", "\"{name}\" is in three days.", *_WHEN, *_PERSONAL,
                    "Cannot make it? Open your personal page and tell us."),
        link_key="personal_url", link_label="Open my page",
    ),
    "reminder_1d": EventSpec(
        subject="Tomorrow: {name}",
        paragraphs=("Hi {first_name},", "\"{name}\" is tomorrow.", *_WHEN, *_PERSONAL,
                    "Cannot make it? Open your personal page and tell us."),
        link_key="personal_url", link_label="Open my page",
    ),
    "checkin_open": EventSpec(
        subject="Check in now: {name}",
        paragraphs=(
            "Hi {first_name},",
            "Check-in for \"{name}\" is open. Press \"I am coming\" on your personal page so you are "
            "put into a Circle when it starts. It starts {start_utc} and check-in closes {checkin_closes_utc}.",
            "Check in here: {personal_url}",
        ),
        link_key="personal_url", link_label="Check in",
    ),
    "started": EventSpec(
        subject="Started: {name}. Your Circle is ready",
        paragraphs=(
            "Hi {first_name},",
            "\"{name}\" has started.",
            "{circle}",
            "Your first step: say hello to your Circle and write one idea. One sentence is enough.",
            "This round ends {round_end_utc}.",
            "Open your Circle here: {personal_url}",
        ),
        link_key="personal_url", link_label="Open my Circle",
    ),
    "opening_started": EventSpec(
        subject="Live now: the opening of {name}",
        paragraphs=(
            "Hi {first_name},",
            "The opening of \"{name}\" is live. Join here: {personal_url}",
            "It runs for {opening_minutes} minutes. Then you are put into your Circle and we send you another message.",
        ),
        link_key="personal_url", link_label="Join the opening",
    ),
    "stuck": EventSpec(
        subject="Someone needs help: {name}",
        paragraphs=(
            "{person_name} in Circle {circle_number} pressed \"I'm stuck\" in \"{name}\".",
            "Open your host page to see everyone who asked for help: {host_url}",
        ),
        link_key="host_url", link_label="Open host page", verified_only=False,
    ),
    "postponed": EventSpec(
        subject="Postponed: {name}",
        paragraphs=(
            "Hi {first_name},",
            "\"{name}\" did not start: only {confirmed_count} people checked in and at least "
            "{min_participants} are needed.",
            "The host will pick a new time and we will write to you again. You do not need to do anything now.",
            "{personal_url}",
        ),
        link_key="personal_url", link_label="Open my page",
    ),
    "postponed_host": EventSpec(
        subject="Action needed: {name} did not start",
        paragraphs=(
            "\"{name}\" did not start: only {confirmed_count} people checked in and at least "
            "{min_participants} are needed.",
            "Open your host page to set a new time, or to start anyway: {host_url}",
        ),
        link_key="host_url", link_label="Open host page", verified_only=False,
    ),
    "rescheduled": EventSpec(
        subject="New time: {name}",
        paragraphs=(
            "Hi {first_name},",
            "\"{name}\" has a new start time: {start_utc}.",
            "See the time in your own timezone: {invite_url}",
            "Add it to your calendar: {ics_url}",
            "You will get a check-in message again in the last {checkin_minutes} minutes before it starts.",
            *_PERSONAL,
        ),
        link_key="personal_url", link_label="Open my page",
    ),
    "cancelled": EventSpec(
        subject="Cancelled: {name}",
        paragraphs=("Hi {first_name},", "\"{name}\" has been cancelled by the host. You do not need to do anything."),
    ),
    "host_created": EventSpec(
        subject="Your meeting is ready: {name}",
        paragraphs=(
            "Your meeting \"{name}\" is ready.",
            *_WHEN,
            "Invite link, share this with everyone: {invite_url}",
            "Your host link (keep it private, anyone who has it can manage the meeting): {host_url}",
        ),
        link_key="host_url", link_label="Open host page", verified_only=False,
    ),
    "host_message": EventSpec(
        subject="Message from the host of {name}",
        paragraphs=("Hi {first_name},", "{message}", "{personal_url}"),
        link_key="personal_url", link_label="Open my page",
    ),
}


def event_spec(event: str) -> EventSpec:
    try:
        return EVENTS[event]
    except KeyError:
        raise ValueError(f"unknown message event: {event}") from None


def _clean(value) -> str:
    return _CONTROL.sub("", str(value)).strip()


def one_line(value) -> str:
    """For anything that goes into an email header: no CR/LF or other control characters."""
    return _WHITESPACE.sub(" ", _CONTROL.sub(" ", str(value))).strip()


def _fields(template: str):
    return [f for _, f, _, _ in _FORMATTER.parse(template) if f]


def _fill(template: str, ctx: dict, mode: str) -> Optional[str]:
    """Fill a template; None if any placeholder is empty/missing."""
    values = {}
    for field in _fields(template):
        raw = ctx.get(field)
        if raw is None or not _clean(raw):
            return None
        if mode == "subject":
            values[field] = one_line(raw)[:150]
        elif mode == "html":
            safe = escape(_clean(raw), quote=True).replace("\n", "<br>")
            values[field] = f'<a href="{safe}">{safe}</a>' if field.endswith("_url") else safe
        else:
            values[field] = _clean(raw)
    return template.format(**values)


def render(event: str, ctx: dict) -> Message:
    spec = event_spec(event)
    subject = _fill(spec.subject, ctx, "subject") or one_line(spec.subject.format_map(_Blank()))
    texts, htmls = [], []
    for paragraph in spec.paragraphs:
        text = _fill(paragraph, ctx, "text")
        if text is None:
            continue
        texts.append(text)
        htmls.append(f"<p>{_fill(paragraph, ctx, 'html')}</p>")
    link = ctx.get(spec.link_key) if spec.link_key else None
    return Message(
        event=event,
        subject=subject,
        text="\n\n".join(texts) + "\n",
        html=_HTML_PAGE.format(body="\n".join(htmls)),
        link=link or None,
        link_label=spec.link_label if link else None,
        stop_url=(_clean(ctx.get("stop_url")) or None) if ctx.get("stop_url") else None,
    )


class _Blank(dict):
    def __missing__(self, key):
        return ""


_HTML_PAGE = (
    '<!DOCTYPE html><html><body style="font-family:Arial,Helvetica,sans-serif;font-size:16px;'
    'line-height:1.5;color:#222;max-width:560px;margin:0 auto;padding:16px">\n{body}\n</body></html>'
)
