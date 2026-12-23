"""The calendar file parses and cannot be injected into."""
import re
from datetime import datetime, timezone

import pytest

from meeting_helpers import START, make_meeting
from services import meeting_service as meetings

pytestmark = pytest.mark.asyncio


def parse_ics(text):
    """Minimal RFC 5545 reader: unfolds lines, returns [(name, params, value)] and checks structure."""
    assert text.endswith("\r\n") and "\n" not in text.replace("\r\n", "")
    raw = text.split("\r\n")[:-1]
    lines = []
    for line in raw:
        assert len(line.encode("utf-8")) <= 75
        if line.startswith(" "):
            lines[-1] += line[1:]
        else:
            lines.append(line)
    props = []
    for line in lines:
        name, _, value = line.partition(":")
        props.append((name.split(";")[0], value))
    return props


async def test_ics_has_one_event_with_the_right_times(db):
    f = await make_meeting(db, name="Town hall", description="About the park", round_time=45)
    props = parse_ics(meetings.ics_for(f, now=datetime(2027, 1, 1, tzinfo=timezone.utc)))
    names = [n for n, _ in props]
    assert names[0] == "BEGIN" and props[0][1] == "VCALENDAR" and props[-1] == ("END", "VCALENDAR")
    assert names.count("BEGIN") == 2 and names.count("END") == 2 and names.count("VEVENT") == 0
    values = dict(props)
    assert values["VERSION"] == "2.0"
    assert values["DTSTART"] == "20270310T180000Z" and values["DTEND"] == "20270310T184500Z"
    assert values["DTSTAMP"] == "20270101T000000Z"
    assert values["SUMMARY"] == "Town hall"
    assert values["UID"] == f"{f.slug}@fractal.example"
    assert values["URL"] == f"https://fractal.example/m/{f.slug}"
    assert "About the park" in values["DESCRIPTION"].replace("\\n", " ")


async def test_ics_event_length_is_between_30_and_60_minutes(db):
    short = await make_meeting(db, round_time=5)
    long = await make_meeting(db, round_time=4320)
    assert dict(parse_ics(meetings.ics_for(short)))["DTEND"] == "20270310T183000Z"
    assert dict(parse_ics(meetings.ics_for(long)))["DTEND"] == "20270310T190000Z"


async def test_ics_escapes_and_cannot_be_injected(db):
    f = await make_meeting(db, name="Meet; now, or \\ never\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:evil",
                           description="line1\nline2\r\nATTENDEE:mailto:x@y.zz")
    text = meetings.ics_for(f)
    props = parse_ics(text)
    assert [n for n, _ in props].count("SUMMARY") == 1
    assert [n for n, _ in props].count("ATTENDEE") == 0
    assert [n for n, _ in props].count("BEGIN") == 2
    summary = dict(props)["SUMMARY"]
    assert "\;" in summary and "\\," in summary and "\\\\" in summary
    assert not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text)


async def test_long_lines_are_folded_and_multibyte_text_is_not_split(db):
    f = await make_meeting(db, name="Möte " * 15, description="å" * 300)
    props = dict(parse_ics(meetings.ics_for(f)))        # parse_ics asserts the 75-octet limit
    assert props["SUMMARY"] == ("Möte " * 15).strip()


async def test_cancelled_meeting_is_marked_cancelled(db):
    f = await make_meeting(db)
    await meetings.cancel(db, f)
    assert dict(parse_ics(meetings.ics_for(f)))["STATUS"] == "CANCELLED"
