#!/usr/bin/env bash
# Start Jitsi when the Fractal app asks for it, stop it when nobody needs it (runs from cron every minute).
#
# The app (in its container, without the Docker socket) writes a heartbeat file:
#     {"until": "<iso utc>", "reason": "...", "written": "<iso utc>"}
# This script reads it:
#     wanted  = the file parses, `until` is in the future, `written` (or the file's age) is under 1 hour old
#     wanted and the stack is not fully running -> docker compose -p fractal-jitsi start   (up -d if no containers exist)
#     not wanted (missing, expired, garbage, too old) and something is running -> stop
#     otherwise nothing, and nothing is logged.
# One line per action goes to ondemand.log (cut down to its last 100 lines above 200 KB).
# `flock` makes overlapping runs harmless: the second one exits at once.
#
# Settings (environment, all optional; the defaults are the real ones):
#     JITSI_WAKE_FILE   /srv/apps/fractal/data/jitsi_wanted.json   (the app's /dbdata is that ./data directory)
#     DOCKER            docker                                      (tests put a fake one here)
#     JITSI_PROJECT     fractal-jitsi
#     ONDEMAND_LOG, ONDEMAND_LOCK   next to this script
#     ONDEMAND_NOW      unix time to pretend it is (tests only)
# Exit code is always 0 unless the lock or log directory is unusable: cron mail on every minute is worse than a log line.
set -u

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WAKE_FILE=${JITSI_WAKE_FILE:-/srv/apps/fractal/data/jitsi_wanted.json}
DOCKER=${DOCKER:-docker}
PROJECT=${JITSI_PROJECT:-fractal-jitsi}
LOG=${ONDEMAND_LOG:-$HERE/ondemand.log}
LOCK=${ONDEMAND_LOCK:-$HERE/.ondemand.lock}
MAX_AGE=3600        # a heartbeat older than this is stale even if its `until` is later
MAX_LOG=204800
NOW=${ONDEMAND_NOW:-$(date +%s)}

log() { printf '%s %s\n' "$(date -u -d "@$NOW" +%FT%TZ)" "$*" >> "$LOG"; }

exec 9>"$LOCK" || exit 1
if ! flock -n 9; then
    log "skipped: another run is still active"
    exit 0
fi

if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt "$MAX_LOG" ]; then
    tail -n 100 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

# Decide: prints "wanted <reason>" or "idle <why>". Pure parsing, stdlib only.
verdict=$(python3 -I - "$WAKE_FILE" "$NOW" "$MAX_AGE" <<'PY'
import json, os, sys
from datetime import datetime, timezone

path, now, max_age = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])

def parse(value):
    if not isinstance(value, str):
        raise ValueError("not a string")
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()

try:
    mtime = os.stat(path).st_mtime
except OSError:
    print("idle no file"); sys.exit(0)
try:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    until = parse(data["until"])
    try:
        written = parse(data["written"])
    except Exception:
        written = mtime
    reason = " ".join(str(data.get("reason", "")).split())[:120] or "no reason given"
except Exception:
    print("idle unreadable file"); sys.exit(0)
if until <= now:
    print("idle expired"); sys.exit(0)
if now - written > max_age or now - mtime > max_age:
    print("idle stale file"); sys.exit(0)
if until - written > 2 * 3600:
    print("idle implausible until"); sys.exit(0)
print("wanted " + reason)
PY
) || verdict="idle parser failed"

cd "$HERE" || exit 1
running=$("$DOCKER" compose -p "$PROJECT" ps --status running -q 2>/dev/null | grep -c .)
total=$("$DOCKER" compose -p "$PROJECT" ps -a -q 2>/dev/null | grep -c .)

case "$verdict" in
wanted*)
    # not every container up: start (fast when they exist; up -d creates them if they were removed)
    if [ "$total" -eq 0 ] || [ "$running" -lt "$total" ]; then
        if [ "$total" -gt 0 ] && "$DOCKER" compose -p "$PROJECT" start >/dev/null 2>&1; then
            log "start ($running of $total were running): ${verdict#wanted }"
        elif "$DOCKER" compose -p "$PROJECT" up -d >/dev/null 2>&1; then
            log "up -d (containers were missing or start failed): ${verdict#wanted }"
        else
            log "ERROR: could not start Jitsi ($running of $total running)"
        fi
    fi
    ;;
*)
    if [ "$running" -gt 0 ]; then
        if "$DOCKER" compose -p "$PROJECT" stop >/dev/null 2>&1; then
            log "stop ($running running): ${verdict#idle }"
        else
            log "ERROR: could not stop Jitsi ($running running)"
        fi
    fi
    ;;
esac
exit 0
