#!/usr/bin/env bash
# Install/refresh the local keepalive guard systemd timer.
# Canonical copies live here in workspace (survives VM replacement);
# /etc/systemd/system is ephemeral, so re-run this after a replacement
# (the 10-min cron guard remains as the recovery path that can do so).
set -eu
BASE=/home/hatch/workspace/local-guard
chmod +x "$BASE/guard.sh"
install -m 644 "$BASE/pax-local-guard.service" /etc/systemd/system/pax-local-guard.service
install -m 644 "$BASE/pax-local-guard.timer" /etc/systemd/system/pax-local-guard.timer
systemctl daemon-reload
systemctl enable --now pax-local-guard.timer
systemctl start pax-local-guard.service
systemctl --no-pager list-timers pax-local-guard.timer
