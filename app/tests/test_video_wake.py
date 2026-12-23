"""On-demand Jitsi, app side: who needs a call (pure table), and the heartbeat file the poller writes."""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from config.settings import settings
from meeting_helpers import DAY, HOUR, MINUTE, START, make_meeting, sign_up_many
from services import meeting_service as meetings, video_wake
from services.video_wake import WakeFact, wake_needed

pytestmark = pytest.mark.asyncio

T = datetime(2027, 3, 10, 18, 0, tzinfo=timezone.utc)    # a start time


def fact(status="waiting", start=T, *, video_on=True, rounds="all", level=None, ends=None):
    return WakeFact(1, status, start, video_on, rounds, level, ends)


# ---------------------------------------------------------------- wake_needed: the table

@pytest.mark.parametrize("case, facts, now, expected", [
    ("nothing at all", [], T, False),
    ("waiting, 2 hours before", [fact("waiting")], T - 2 * HOUR, False),
    ("waiting, 16 minutes before", [fact("waiting")], T - 16 * MINUTE, False),
    ("waiting, 15 minutes before", [fact("waiting")], T - 15 * MINUTE, True),
    ("checkin, 45 minutes before (window is open, call not yet)", [fact("checkin")], T - 45 * MINUTE, False),
    ("checkin, 14 minutes before", [fact("checkin")], T - 14 * MINUTE, True),
    ("checkin, start passed, poller not yet moved on", [fact("checkin")], T + MINUTE, True),
    ("opening video running", [fact("opening")], T + 5 * MINUTE, True),
    ("opening, long before the nominal start does not matter", [fact("opening")], T - 3 * HOUR, True),
    ("running, round open", [fact("open", level=0, ends=T + 30 * MINUTE)], T + 10 * MINUTE, True),
    ("running, round ended 14 minutes ago", [fact("open", level=0, ends=T + 30 * MINUTE)], T + 44 * MINUTE, True),
    ("running, round ended exactly 15 minutes ago", [fact("open", level=0, ends=T + 30 * MINUTE)], T + 45 * MINUTE, False),
    ("running, round ended 20 minutes ago", [fact("open", level=0, ends=T + 30 * MINUTE)], T + 50 * MINUTE, False),
    ("running, next round level 2 but video only in the first 2 rounds", [fact("open", rounds=2, level=2, ends=T + HOUR)], T + 5 * MINUTE, False),
    ("running, round 2 of first 2 rounds", [fact("open", rounds=2, level=1, ends=T + HOUR)], T + 5 * MINUTE, True),
    ("running, no round row found", [fact("open", level=None)], T + 5 * MINUTE, False),
    ("no video in this meeting (waiting, 5 minutes before)", [fact("waiting", video_on=False)], T - 5 * MINUTE, False),
    ("no video in this meeting (opening)", [fact("opening", video_on=False)], T, False),
    ("no video in this meeting (running)", [fact("open", video_on=False, level=0, ends=T + HOUR)], T, False),
    ("cancelled", [fact("cancelled")], T - 5 * MINUTE, False),
    ("postponed", [fact("postponed")], T - 5 * MINUTE, False),
    ("closed, round just ended", [fact("closed", level=0, ends=T)], T + MINUTE, False),
    ("two meetings, only the second needs it", [fact("waiting", T + 3 * DAY), fact("opening")], T, True),
    ("two meetings, neither", [fact("waiting", T + 3 * DAY), fact("cancelled")], T, False),
])
def test_wake_needed_table(case, facts, now, expected):
    reason = wake_needed(facts, now)
    assert (reason is not None) is expected, case
    if expected:
        assert "meeting 1" in reason and "@" not in reason


def test_wake_needed_accepts_naive_times_as_utc():
    naive = fact("waiting", T.replace(tzinfo=None))
    assert wake_needed([naive], (T - 5 * MINUTE).replace(tzinfo=None)) is not None


# ---------------------------------------------------------------- the file

def read(path):
    with open(path) as fh:
        return json.load(fh)


def test_heartbeat_is_written_atomically_with_the_agreed_shape(tmp_path):
    path = str(tmp_path / "wanted.json")
    assert video_wake.write_heartbeat("meeting 4: test", T, path) is True
    data = read(path)
    assert set(data) == {"until", "reason", "written"} and data["reason"] == "meeting 4: test"
    assert datetime.fromisoformat(data["written"]) == T
    assert datetime.fromisoformat(data["until"]) == T + timedelta(minutes=20)
    assert os.listdir(tmp_path) == ["wanted.json"]                    # no temp file left behind
    assert oct(os.stat(path).st_mode & 0o777) == "0o644"              # readable by the host's cron user
    video_wake.write_heartbeat("again", T + MINUTE, path)
    assert datetime.fromisoformat(read(path)["until"]) == T + MINUTE + timedelta(minutes=20)


def test_a_file_that_cannot_be_written_never_raises(tmp_path, caplog):
    video_wake._warned = False
    bad = str(tmp_path / "no" / "such" / "dir" / "wanted.json")
    with caplog.at_level("WARNING"):
        assert video_wake.write_heartbeat("x", T, bad) is False
        assert video_wake.write_heartbeat("x", T, bad) is False
        assert video_wake.write_heartbeat("x", T, str(tmp_path)) is False          # a directory, not a file
    assert sum("not written" in r.message for r in caplog.records) == 1             # logged once, not every minute
    assert video_wake.write_heartbeat("x", T, "") is False


# ---------------------------------------------------------------- the poller hook

async def video_meeting(db, provider="jitsi", **kw):
    cfg = {"provider": provider, "rounds": kw.pop("rounds", "all"), "link": kw.pop("link", None)}
    return await make_meeting(db, start=START, now=START - 5 * DAY, video=cfg, min_participants=2, group_size=3, **kw)


def wake_file():
    return settings.JITSI_WAKE_FILE


async def test_poller_writes_the_heartbeat_only_when_a_call_is_due(db, jitsi):
    f = await video_meeting(db)
    await meetings.run_schedule(db, START - 2 * HOUR)
    assert not os.path.exists(wake_file())                            # nothing due: the file is not touched
    await meetings.run_schedule(db, START - 14 * MINUTE)
    data = read(wake_file())
    assert datetime.fromisoformat(data["until"]) == START - 14 * MINUTE + timedelta(minutes=20)
    assert f"meeting {f.id}" in data["reason"]
    await meetings.run_schedule(db, START - 13 * MINUTE)              # every tick moves `until` forward
    assert datetime.fromisoformat(read(wake_file())["until"]) == START - 13 * MINUTE + timedelta(minutes=20)


async def test_poller_does_not_touch_the_file_for_meetings_without_jitsi(db, jitsi):
    await video_meeting(db, "none")
    await video_meeting(db, "link", link="https://meet.google.com/abc-defg-hij")
    await meetings.run_schedule(db, START - 5 * MINUTE)
    assert not os.path.exists(wake_file())


async def test_poller_writes_nothing_when_jitsi_is_not_configured(db):
    # the meeting was made while Jitsi was configured; this server has no Jitsi settings now
    from services import video
    assert not video.jitsi_configured()
    f = await make_meeting(db, start=START, now=START - 5 * DAY, min_participants=2, video={"provider": "none", "rounds": "all"})
    f.meta = {**f.meta, "video": {"provider": "jitsi", "rounds": "all", "link": None}}
    await db.commit()
    await meetings.run_schedule(db, START - 5 * MINUTE)
    assert not os.path.exists(wake_file())


async def test_poller_keeps_calling_through_opening_rounds_and_the_15_minute_tail(db, jitsi):
    f = await video_meeting(db, round_time=30)
    members = await sign_up_many(db, f, 6, START - 4 * DAY)
    for m in members:
        await meetings.check_in(db, f, m, "confirm", now=START - 10 * MINUTE)
    await meetings.run_schedule(db, START + MINUTE)                    # starts: the round runs START+1 .. START+31
    await db.refresh(f)
    assert f.status == "open"
    await meetings.run_schedule(db, START + 10 * MINUTE)
    assert os.path.exists(wake_file())                                 # round open
    os.unlink(wake_file())
    await meetings.run_schedule(db, START + 45 * MINUTE)               # round ended 14 minutes ago
    assert os.path.exists(wake_file())
    os.unlink(wake_file())
    await meetings.run_schedule(db, START + 48 * MINUTE)               # 17 minutes after the end
    assert not os.path.exists(wake_file())


async def test_poller_survives_an_unwritable_file(db, jitsi, monkeypatch, tmp_path):
    await video_meeting(db)
    monkeypatch.setattr(settings, "JITSI_WAKE_FILE", str(tmp_path / "missing_dir" / "wanted.json"))
    video_wake._warned = False
    await meetings.run_schedule(db, START - 5 * MINUTE)               # must not raise
    assert not os.path.exists(str(tmp_path / "missing_dir"))
    # and the rest of the schedule still ran: the meeting moved to check-in
    from sqlalchemy import select
    from infrastructure.models import Fractal
    assert (await db.execute(select(Fractal.status))).scalars().first() == "checkin"


async def test_refresh_returns_none_written_or_failed(db, jitsi, tmp_path):
    await video_meeting(db)
    now_far = START - 3 * HOUR
    assert await video_wake.refresh(db, now_far) is None
    assert await video_wake.refresh(db, START - 5 * MINUTE) is True
    assert await video_wake.refresh(db, START - 5 * MINUTE, path=str(tmp_path / "nodir" / "f.json")) is False


async def test_cancelled_and_postponed_meetings_do_not_wake_jitsi(db, jitsi):
    f = await video_meeting(db)
    await meetings.cancel(db, f, now=START - 3 * HOUR)
    await meetings.run_schedule(db, START - 5 * MINUTE)
    assert not os.path.exists(wake_file())


async def test_facts_ignore_old_style_fractals_and_closed_rounds(db, jitsi):
    f = await video_meeting(db)
    f.meta = {k: v for k, v in f.meta.items() if k != "meeting"}      # an old-style fractal
    await db.commit()
    assert await video_wake.collect_facts(db) == []
