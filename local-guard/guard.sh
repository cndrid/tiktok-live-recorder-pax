#!/usr/bin/env bash
# Local keepalive guard (2026-12-31): runs every 60s from systemd timer,
# no cron agent runs / no AI tokens. Purpose: revive TikTok recorder +
# Catatin within ~1 minute after a VM reboot, and keep the VM active
# (reboots had become ~every 10 min coinciding with the 10-min cron guard).
# Clean command line only: never embed recorder/backend process patterns
# here (pgrep self-match trap, see AGENTS.md).
set -u
export HOME=/home/hatch
# Egress proxy works without credentials (verified 2026-12-31); systemd
# services do not inherit the per-shell rotating proxy credentials.
export HTTPS_PROXY=http://hatch-egress-proxy:3128
export HTTP_PROXY=http://hatch-egress-proxy:3128
export https_proxy=http://hatch-egress-proxy:3128
export http_proxy=http://hatch-egress-proxy:3128
export ALL_PROXY=http://hatch-egress-proxy:3128
export all_proxy=http://hatch-egress-proxy:3128
export NO_PROXY=localhost,127.0.0.1,::1
export no_proxy=localhost,127.0.0.1,::1
export NODE_USE_ENV_PROXY=1

BASE=/home/hatch/workspace/local-guard
mkdir -p "$BASE/logs" "$BASE/state"
exec 9>"$BASE/state/guard2.lock"
flock -n 9 || exit 0

BOOT_ID=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)
echo "[$(date '+%F %T')] guard boot_id=$BOOT_ID uptime_s=$(cut -d. -f1 /proc/uptime)" >> "$BASE/logs/guard.log"
# Bound log size (~1 MB).
if [ "$(stat -c%s "$BASE/logs/guard.log" 2>/dev/null || echo 0)" -gt 1048576 ]; then
  tail -n 2000 "$BASE/logs/guard.log" > "$BASE/logs/guard.log.tmp" && mv "$BASE/logs/guard.log.tmp" "$BASE/logs/guard.log"
fi

# 1) TikTok recorder + uploader + local Bot API (idempotent, starts only dead).
bash /home/hatch/workspace/tiktok-recorder/watchdog.sh 9>&- >> "$BASE/logs/guard.log" 2>&1 || true
# 1b) One-off recordings (temporary marker, self-removing; not in USERS).
bash /home/hatch/workspace/tiktok-recorder/oneoff.sh 9>&- >> "$BASE/logs/guard.log" 2>&1 || true

# 2) Catatin: full watch.sh does a git fetch, so run it on boot change,
#    every 10th cycle, or immediately when health checks fail.
COUNT_FILE="$BASE/state/count"
BOOT_FILE="$BASE/state/boot_id"
count=$(cat "$COUNT_FILE" 2>/dev/null || echo 0)
count=$((count + 1)); echo "$count" > "$COUNT_FILE"
last_boot=$(cat "$BOOT_FILE" 2>/dev/null || echo "")
echo "$BOOT_ID" > "$BOOT_FILE"
healthy=1
curl -sf --max-time 3 http://127.0.0.1:8000/api/state >/dev/null 2>&1 || healthy=0
curl -sf --max-time 3 http://127.0.0.1:3001/status >/dev/null 2>&1 || healthy=0
if [ "$healthy" = 0 ] || [ "$BOOT_ID" != "$last_boot" ] || [ $((count % 10)) -eq 0 ]; then
  # If both Catatin PIDs are truly dead, clear the crash-loop stamp so
  # watch.sh revives immediately instead of waiting out 600s (e.g. after
  # a cgroup kill or reboot where .last_restart is fresh).
  if [ "$healthy" = 0 ]; then
    alive_any=0
    for pf in /home/hatch/workspace/bot/Catatin/backend.pid /home/hatch/workspace/bot/Catatin/gateway.pid; do
      p=$(cat "$pf" 2>/dev/null || echo "")
      [ -n "$p" ] && [ -d "/proc/$p" ] && alive_any=1
    done
    [ "$alive_any" = 0 ] && rm -f /home/hatch/workspace/bot/.last_restart
  fi
  bash /home/hatch/workspace/bot/watch.sh 9>&- >> "$BASE/logs/guard.log" 2>&1 || true
fi
exit 0
