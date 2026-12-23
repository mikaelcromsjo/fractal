# app/services/video_wake.py
"""Wake Jitsi on demand: the heartbeat file.

Jitsi is stopped most of the time (about 450 MB of RAM when it runs). This app runs in a container and
must NOT hold the Docker socket, so it only writes a small file on the shared `./data` mount; a cron job
on the host (deploy/jitsi/ondemand.sh) reads it and starts or stops the stack.

    {"until": "<iso utc>", "reason": "...", "written": "<iso utc>"}

The poller (meeting_service.run_schedule) calls `refresh` every tick. While some meeting needs a call
within the next 20 minutes the file is rewritten with `until = now + 20 min`. When nothing needs a call the
file is NOT touched: the host script lets it expire and stops Jitsi.

Who needs a call (`wake_needed`, pure, table-tested in tests/test_video_wake.py), only for meetings whose video
really is Jitsi (provider jitsi AND Jitsi configured on this server):
  (a) waiting/checkin within 15 minutes before the start (or past the start, until the poller moves on), or opening;
  (b) running (`open`) with a video round open, or whose round ended less than 15 minutes ago.
A cancelled, postponed or finished meeting never wakes it.

`refresh` never raises: if the file cannot be written it logs once and the pages simply show "the call room is
not ready" until the 90 second fallback offers the host's link.
"""
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import settings
from infrastructure.models import Fractal, Round
from services import video

logger = logging.getLogger(__name__)

LEAD = timedelta(minutes=15)       # wake this long before the start
TAIL = timedelta(minutes=15)       # keep up this long after a round ends (matches the JWT grace)
HEARTBEAT = timedelta(minutes=20)  # `until` = now + this, refreshed every poller tick
WAKE_STATUSES = ("waiting", "checkin", "opening", "open")

_warned = False                    # log a write failure once, not every minute


@dataclass(frozen=True)
class WakeFact:
    """What `wake_needed` needs to know about one meeting."""
    fractal_id: int
    status: str
    start_at: datetime
    video_on: bool                           # video really is Jitsi
    rounds: object = "all"                   # the meeting's video.rounds ("all" or N)
    round_level: Optional[int] = None        # the latest round (status open only)
    round_ends_at: Optional[datetime] = None


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def wake_needed(facts: Iterable[WakeFact], now: datetime) -> Optional[str]:
    """Why Jitsi is wanted right now (a short sentence), or None. Pure."""
    now = _utc(now)
    for f in facts:
        if not f.video_on:
            continue
        if f.status == "opening":
            return f"meeting {f.fractal_id}: opening video running, Circles about to start"
        if f.status in ("waiting", "checkin") and now >= _utc(f.start_at) - LEAD:
            return f"meeting {f.fractal_id}: starts within {int(LEAD.total_seconds() // 60)} minutes"
        if f.status == "open" and f.round_level is not None:
            if not video.rounds_cover(f.rounds, f.round_level):
                continue
            if f.round_ends_at is None or now < _utc(f.round_ends_at) + TAIL:
                return f"meeting {f.fractal_id}: round {f.round_level + 1} with video"
    return None


async def collect_facts(db: AsyncSession) -> list:
    """WakeFacts for every new-flow meeting that could need a call. Reads only; short."""
    rows = (await db.execute(select(Fractal).where(Fractal.status.in_(WAKE_STATUSES)))).scalars().all()
    facts = []
    for f in rows:
        meta = f.meta or {}
        if not meta.get("meeting") or meta.get("demo") or video.effective(meta.get("video"))[0] != "jitsi" or f.start_date is None:
            continue
        level = ends = None
        if f.status == "open":
            rnd = (await db.execute(select(Round).where(Round.fractal_id == f.id, Round.status != "closed")
                                    .order_by(Round.level.desc(), Round.id.desc()).limit(1))).scalars().first()
            if rnd is None:
                continue
            level = rnd.level or 0
            try:
                minutes = int(meta.get("round_time") or settings.ROUND_TIME_DEFAULT)
            except (TypeError, ValueError):
                minutes = settings.ROUND_TIME_DEFAULT
            ends = _utc(rnd.started_at) + timedelta(minutes=minutes) if rnd.started_at else None
        rounds = (meta.get("video") or {}).get("rounds", "all")
        facts.append(WakeFact(f.id, f.status, _utc(f.start_date), True, rounds, level, ends))
    return facts


def write_heartbeat(reason: str, now: datetime, path: Optional[str] = None) -> bool:
    """Atomically write the file (tmp + os.replace). True on success; never raises."""
    global _warned
    path = settings.JITSI_WAKE_FILE if path is None else path
    if not path:
        return False
    now = _utc(now)
    body = {"until": (now + HEARTBEAT).isoformat(), "reason": reason, "written": now.isoformat()}
    tmp = f"{path}.tmp{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(body, fh)
            fh.write("\n")
        os.chmod(tmp, 0o644)             # the host's cron user must be able to read it
        os.replace(tmp, path)
        _warned = False
        return True
    except Exception as exc:  # noqa: BLE001 - read-only mount, missing directory, full disk ...
        if not _warned:
            logger.warning("jitsi wake file %s not written (%s); video falls back to the host link / none",
                           path, type(exc).__name__)
            _warned = True
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


async def refresh(db: AsyncSession, now: Optional[datetime] = None, path: Optional[str] = None) -> Optional[bool]:
    """One poller tick: write the heartbeat if a call is needed. Returns True/False for written / failed
    and None when no call is needed (file untouched). Never raises."""
    try:
        if not video.jitsi_configured():
            return None
        now = _utc(now or datetime.now(timezone.utc))
        reason = wake_needed(await collect_facts(db), now)
        if reason is None:
            return None
        return write_heartbeat(reason, now, path)
    except Exception as exc:  # noqa: BLE001 - the poller must go on whatever happens here
        logger.warning("jitsi wake check failed: %s", type(exc).__name__)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None
