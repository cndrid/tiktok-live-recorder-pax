#!/usr/bin/env bash
# Local Telegram Bot API server (2 GB uploads), 127.0.0.1:8081, --local.
# Idempotent. api-id/hash passed via env (not argv/ps). Outbound MTProto
# must go through the egress HTTP proxy (direct TCP is intercepted), so the
# server runs under proxychains4 with a config regenerated each start from
# $HTTPS_PROXY (credentials rotate per shell; config file is chmod 600).
set -u
BASE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$BASE/bot-api-data" "$BASE/logs" "$BASE/state"
PIDFILE="$BASE/state/bot-api.pid"
if [ -f "$PIDFILE" ]; then
  pid="$(cat "$PIDFILE" 2>/dev/null)"
  if [ -n "$pid" ] && [ -d "/proc/$pid" ] && tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -q telegram-bot-api; then
    exit 0
  fi
fi
export TELEGRAM_API_ID="$(cat "$BASE/.secrets/telegram_api_id")"
export TELEGRAM_API_HASH="$(cat "$BASE/.secrets/telegram_api_hash")"
CONF="$BASE/state/proxychains.conf"
cat > "$CONF" <<'EOF'
strict_chain
proxy_dns
remote_dns_subnet 224
tcp_read_time_out 15000
tcp_connect_time_out 8000
localnet 127.0.0.0/255.0.0.0
[ProxyList]
socks5 127.0.0.1 1080
EOF
# SOCKS5 bridge to egress HTTP proxy (proxychains http mode crashes with
# TDLib nonblocking sockets; socks5 mode + own bridge works).
if ! ss -tln 2>/dev/null | grep -q '127.0.0.1:1080'; then
  setsid nohup "$BASE/.venv/bin/python" "$BASE/socks_bridge.py" \
    >> "$BASE/logs/socks-bridge.log" 2>&1 < /dev/null 9>&- &
  echo $! > "$BASE/state/socks-bridge.pid"
  sleep 1
fi
setsid nohup "$HOME/tools/proxychains/bin/proxychains4" -q -f "$CONF" \
  "$BASE/bin/telegram-bot-api" \
  --local --http-port=8081 --http-ip-address=127.0.0.1 \
  --dir="$BASE/bot-api-data" \
  --log="$BASE/logs/bot-api.log" -v 2 \
  >> "$BASE/logs/bot-api-stdout.log" 2>&1 < /dev/null 9>&- &
echo $! > "$PIDFILE"
echo "[$(date '+%F %T')] bot-api started pid $!" >> "$BASE/logs/watchdog.log"
