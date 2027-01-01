#!/usr/bin/env bash
# One-off recording (owner request): a temporary marker file
# state/oneoff-<user> containing an expiry epoch. While the marker is
# unexpired this script (called by the local guard every minute)
# keeps a recorder for that user alive with the same flags/quota as
# listed users, so a VM reboot resumes it. The user is NOT in
# watchdog.sh USERS. On expiry the recorder is stopped and the
# marker removed: it self-removes and never becomes a listed user.
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$BASE/recordings" "$BASE/logs" "$BASE/state"
now=$(date +%s)
for marker in "$BASE"/state/oneoff-*; do
  [ -f "$marker" ] || continue
  user="${marker##*/oneoff-}"
  expiry=$(cat "$marker" 2>/dev/null || echo 0)
  pidfile="$BASE/state/recorder-$user.pid"
  pid=$(cat "$pidfile" 2>/dev/null || echo "")
  alive=0
  if [ -n "$pid" ] && [ -d "/proc/$pid" ] && \
     tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q -- "-user $user"; then
    alive=1
  fi
  if [ "$now" -ge "$expiry" ]; then
    [ "$alive" = 1 ] && kill "$pid" 2>/dev/null || true
    rm -f "$marker"
    echo "[$(date '+%F %T')] oneoff $user expired, marker removed" >> "$BASE/logs/watchdog.log"
    continue
  fi
  if [ "$alive" = 0 ]; then
    cd "$BASE" || exit 1
    setsid nohup "$BASE/.venv/bin/python" src/main.py \
      -user "$user" \
      -mode automatic \
      -automatic_interval 2 \
      -duration 2100 \
      -output "$BASE/recordings" \
      -no-update-check \
      >> "$BASE/logs/recorder-$user.log" 2>&1 < /dev/null 9>&- &
    echo $! > "$pidfile"
    echo "[$(date '+%F %T')] oneoff recorder $user started pid $!" >> "$BASE/logs/watchdog.log"
  fi
done
exit 0
