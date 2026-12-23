#!/usr/bin/env bash
# Tests for deploy/jitsi/ondemand.sh against a FAKE `docker` (no real stack is touched).
#   bash scripts/test_ondemand.sh            (from the repo root; needs bash, flock, python3)
# The fake docker keeps its state in a temp dir: how many containers run, how many exist, what was called.
set -u
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPT=${ONDEMAND_SH:-}
if [ -z "$SCRIPT" ]; then
  for c in "$HERE/../deploy/jitsi/ondemand.sh" "$HERE/../../../deploy/jitsi/ondemand.sh"; do
    [ -f "$c" ] && SCRIPT=$(cd "$(dirname "$c")" && pwd)/ondemand.sh && break
  done
fi
[ -n "$SCRIPT" ] && [ -f "$SCRIPT" ] || { echo "ondemand.sh not found (set ONDEMAND_SH)"; exit 2; }

T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
FAILS=0; PASSES=0

cat > "$T/docker" <<'STUB'
#!/usr/bin/env bash
# fake docker: only `compose -p P ps [--status running] -q | start | stop | up -d`
echo "$*" >> "$FAKE_DIR/calls"
args="$*"
running=$(cat "$FAKE_DIR/running"); total=$(cat "$FAKE_DIR/total")
case "$args" in
  *"ps --status running -q"*) for ((i=0;i<running;i++)); do echo "c$i"; done ;;
  *"ps -a -q"*) for ((i=0;i<total;i++)); do echo "c$i"; done ;;
  *" start") [ -f "$FAKE_DIR/fail_start" ] && exit 1; [ "$total" -gt 0 ] || exit 1; echo "$total" > "$FAKE_DIR/running" ;;
  *" up -d") [ -f "$FAKE_DIR/fail_up" ] && exit 1; echo 4 > "$FAKE_DIR/total"; echo 4 > "$FAKE_DIR/running" ;;
  *" stop") [ -f "$FAKE_DIR/fail_stop" ] && exit 1; echo 0 > "$FAKE_DIR/running" ;;
  *) exit 0 ;;
esac
STUB
chmod +x "$T/docker"

export FAKE_DIR="$T/state"; export DOCKER="$T/docker"
export JITSI_WAKE_FILE="$T/wanted.json" ONDEMAND_LOG="$T/ondemand.log" ONDEMAND_LOCK="$T/lock"
NOW=$(date +%s); export ONDEMAND_NOW=$NOW
iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%S+00:00; }

reset() { # running total
  rm -rf "$FAKE_DIR"; mkdir -p "$FAKE_DIR"; echo "$1" > "$FAKE_DIR/running"; echo "$2" > "$FAKE_DIR/total"
  rm -f "$JITSI_WAKE_FILE" "$ONDEMAND_LOG" "$ONDEMAND_LOCK"; : > "$FAKE_DIR/calls"
}
beat() { # until_offset written_offset [reason]
  printf '{"until": "%s", "reason": "%s", "written": "%s"}\n' "$(iso $((NOW+$1)))" "${3:-meeting 7: test}" "$(iso $((NOW+$2)))" > "$JITSI_WAKE_FILE"
}
run() { bash "$SCRIPT"; RC=$?; }
calls() { grep -cE " (start|stop|up -d)$" "$FAKE_DIR/calls"; }
ok() { PASSES=$((PASSES+1)); echo "  ok    $1"; }
bad() { FAILS=$((FAILS+1)); echo "  FAIL  $1"; }
expect() { # name condition-result
  if [ "$2" = "0" ]; then ok "$1"; else bad "$1"; fi
}
running() { cat "$FAKE_DIR/running"; }
logged() { grep -q "$1" "$ONDEMAND_LOG" 2>/dev/null; }

echo "ondemand.sh: $SCRIPT"

reset 0 4; beat 1200 0; run
[ "$RC" = 0 ] && [ "$(running)" = 4 ] && logged "start (0 of 4" && logged "meeting 7: test"; expect "wanted + stopped -> start, one log line with the reason" $?
[ "$(wc -l < "$ONDEMAND_LOG")" = 1 ]; expect "exactly one log line" $?

run
[ "$(calls)" = 1 ] && [ "$(wc -l < "$ONDEMAND_LOG")" = 1 ]; expect "second run while up: no second start, nothing logged" $?

reset 4 4; beat 600 -60; run
[ "$(calls)" = 0 ] && [ ! -s "$ONDEMAND_LOG" ]; expect "wanted + running -> no-op, no log" $?

reset 4 4; beat -30 -1200; run
[ "$(running)" = 0 ] && logged "stop (4 running): expired"; expect "expired + running -> stop" $?

reset 0 4; beat -30 -1200; run
[ "$(calls)" = 0 ] && [ ! -s "$ONDEMAND_LOG" ]; expect "expired + stopped -> no-op" $?

reset 4 4; run
[ "$(running)" = 0 ] && logged "no file"; expect "missing file + running -> stop" $?

reset 0 4; run
[ "$(calls)" = 0 ]; expect "missing file + stopped -> no-op" $?

reset 4 4; echo 'not json {{{' > "$JITSI_WAKE_FILE"; run
[ "$(running)" = 0 ] && logged "unreadable"; expect "garbage file + running -> stop" $?

reset 4 4; echo '{"until": 5, "written": []}' > "$JITSI_WAKE_FILE"; run
[ "$(running)" = 0 ]; expect "wrong types -> counts as expired" $?

reset 4 4; echo '{"until": "never"}' > "$JITSI_WAKE_FILE"; run
[ "$(running)" = 0 ]; expect "unparsable until -> stop" $?

reset 4 4; beat 600 -4200; run
[ "$(running)" = 0 ] && logged "stale"; expect "heartbeat written 70 min ago but until still ahead -> stale -> stop" $?

reset 4 4; beat 18000 0; run
[ "$(running)" = 0 ] && logged "implausible"; expect "until 5 h ahead of written -> not trusted -> stop" $?

reset 0 4; printf '{"until": "%s", "reason": "z"}\n' "$(date -u -d "@$((NOW+300))" +%Y-%m-%dT%H:%M:%SZ)" > "$JITSI_WAKE_FILE"; run
[ "$(running)" = 4 ]; expect "Z suffix and no 'written' (file age used) -> start" $?

reset 2 4; beat 900 0; run
[ "$(running)" = 4 ] && logged "start (2 of 4"; expect "wanted + half running -> start" $?

reset 0 0; beat 900 0; run
[ "$(running)" = 4 ] && logged "up -d"; expect "wanted + no containers at all -> up -d" $?

reset 0 4; beat 900 0; touch "$FAKE_DIR/fail_start"; run
[ "$RC" = 0 ] && [ "$(running)" = 4 ] && logged "up -d"; expect "start fails -> falls back to up -d" $?

reset 0 4; beat 900 0; touch "$FAKE_DIR/fail_start" "$FAKE_DIR/fail_up"; run
[ "$RC" = 0 ] && [ "$(running)" = 0 ] && logged "ERROR: could not start"; expect "everything fails -> ERROR line, exit code 0" $?

reset 4 4; beat -30 -100; touch "$FAKE_DIR/fail_stop"; run
[ "$RC" = 0 ] && logged "ERROR: could not stop"; expect "stop fails -> ERROR line, exit code 0" $?

reset 0 4; beat 900 0
( exec 8>"$ONDEMAND_LOCK"; flock 8; sleep 3 ) & holder=$!
sleep 0.6; run; wait $holder
[ "$RC" = 0 ] && [ "$(calls)" = 0 ] && logged "skipped: another run"; expect "lock held by another run -> skipped, no docker call" $?

reset 0 4; beat 900 0; head -c 250000 /dev/zero | tr '\0' 'x' | fold -w 80 > "$ONDEMAND_LOG"
run
[ "$(stat -c %s "$ONDEMAND_LOG")" -lt 20000 ] && logged "start"; expect "log above 200 KB is cut to its last lines" $?

reset 0 4; beat 900 0 'line one\nline two'; run
[ "$(wc -l < "$ONDEMAND_LOG")" = 1 ]; expect "a reason with a newline cannot make a second log line" $?

echo
echo "passed $PASSES, failed $FAILS"
[ "$FAILS" = 0 ]
