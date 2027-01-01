#!/usr/bin/env bash
# Watchdog for TikTok live recorders + Telegram uploader.
# Run from cron every 5 minutes. Silent when healthy; starts whatever is dead.
# Survives host reboots because cron re-runs it; processes are detached.
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$BASE/recordings" "$BASE/logs" "$BASE/state"

# One recorder process per username. Add usernames here.
USERS=("_chiara_digio_" "ncldwgn_" "deezheree" "deezsspam" "cyngkamu._" "panggilanyasiss" "lissa09090" "elsoftspoken18" "serenesharing_" "terika333")

# Single watchdog instance at a time.
exec 9>"$BASE/state/watchdog.lock"
flock -n 9 || exit 0
# Evidence: log boot identity each run so a host reboot (new boot_id,
# low uptime, all PIDs gone) is distinguishable from this guard
# restarting healthy processes (it never kills; alive() only starts
# what is dead). 2026-12-31 fragmentation investigation.
echo "[$(date '+%F %T')] guard run boot_id=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null) uptime_s=$(cut -d. -f1 /proc/uptime)" >> "$BASE/logs/watchdog.log"

alive() { # pidfile marker
  local pidfile="$1" marker="$2" pid
  [ -f "$pidfile" ] || return 1
  pid="$(cat "$pidfile" 2>/dev/null)"
  [ -n "$pid" ] && [ -d "/proc/$pid" ] || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q -- "$marker"
}

# --- Recorders: automatic polling every 2 minutes, 35-minute cap per
# --- LIVE SESSION (-duration 2100, owner rule 2026-12-29): patched
# --- automatic mode records only the first 35 min of a session
# --- (room_id), then waits for offline; next session records again.
# --- Cumulative seconds persist in state/recorded-session-<user>.json.
# --- Update check OFF,
# --- no -telegram (our own Bot API uploader handles upload),
# --- no -proxy argument (env proxy is inherited; passing it would log
# --- the proxy credential in the recorder log).
for user in "${USERS[@]}"; do
  pidfile="$BASE/state/recorder-$user.pid"
  # Migration: pre-2026-12-29 single recorder used state/recorder.pid and
  # logs/recorder.log for _chiara_digio_. Adopt its pid so a running
  # (possibly recording) process is never killed/duplicated; it keeps
  # writing to the old log until its next natural restart.
  if [ ! -f "$pidfile" ] && [ "$user" = "_chiara_digio_" ] \
     && alive "$BASE/state/recorder.pid" "-user _chiara_digio_"; then
    cp "$BASE/state/recorder.pid" "$pidfile"
  fi
  if ! alive "$pidfile" "-user $user"; then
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
    echo "[$(date '+%F %T')] recorder $user started pid $!" >> "$BASE/logs/watchdog.log"
  fi
done

# --- Local Bot API server (2 GB uploads) + SOCKS bridge.
bash "$BASE/bot-api.sh" || true

# --- Uploader: watches recordings/, splits, uploads via local Bot API.
if ! alive "$BASE/state/uploader.pid" "uploader.py"; then
  cd "$BASE" || exit 1
  setsid nohup "$BASE/.venv/bin/python" "$BASE/uploader.py" \
    >> "$BASE/logs/uploader.log" 2>&1 < /dev/null 9>&- &
  echo $! > "$BASE/state/uploader.pid"
  echo "[$(date '+%F %T')] uploader started pid $!" >> "$BASE/logs/watchdog.log"
fi

# --- Username-change detection (owner request 2026-12-29): resolves each
# --- tracked username to its stable TikTok id/secUid at most every 6h
# --- (throttled inside username_check.py, state/username-check.json).
# --- On a likely rename it writes state/USERNAME_CHANGED_<user> +
# --- state/username-alerts.log and prints a loud "!!! USERNAME ALERT"
# --- line to stdout so the cron agent reports it to the owner.
# --- Never let it break the watchdog.
timeout 180 "$BASE/.venv/bin/python" "$BASE/username_check.py" "${USERS[@]}" || true
exit 0
