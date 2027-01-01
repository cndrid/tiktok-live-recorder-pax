# TikTok live recorder — local setup (6 streamers -> Telegram)

Installed 2026-12-29. Upstream: Michele0303/tiktok-live-recorder v7.8.6
(commit 5d9261f) in this directory, deps in `.venv/`.

## Pieces
- Recorders: upstream `src/main.py`, ONE PROCESS PER USERNAME
  (`_chiara_digio_`, `ncldwgn_`, `deezheree`, `deezsspam`, `cyngkamu._`,
  `panggilanyasiss` — list is `USERS` in watchdog.sh),
  automatic mode, poll every 2 min, `-duration 2100` (35-min cap per
  LIVE SESSION, owner rule 2026-12-29: record only the first 35 min,
  then stop and do not record again for that session; next separate
  session records again), output `recordings/`, ALWAYS
  `-no-update-check`, never `-telegram` (upstream Telegram upload is
  Telethon/user-account; not used). Pidfiles `state/recorder-<user>.pid`,
  logs `logs/recorder-<user>.log` (Chiara's pre-2026-12-29 process was
  adopted, still writing to old `logs/recorder.log` until next restart).
- `uploader.py`: our Bot API uploader. Watches `recordings/`, waits for a
  file to be stable 60s, splits with ffmpeg stream-copy, uploads parts
  (sendVideo, sendDocument fallback) with retries, deletes local after
  success. Skips raw `*_flv.mp4` when converted `*.mp4` sibling exists
  (duplicate upload observed 2026-12-29); if no sibling appears within
  10 min it uploads the raw file so failed conversion loses nothing.
  Before upload every file is remuxed (ffmpeg stream-copy, genpts,
  make_zero, movflags +faststart; re-encode libx264/aac fallback) to
  `state/remuxed/` and verified ffprobe duration + moov-before-mdat;
  raw is never uploaded (raw *_flv.mp4 after reboot showed no duration
  and could not seek in Telegram, owner report 2026-12-29). Split parts
  get faststart via segment options and are verified/remuxed likewise.
  Caption username derived from filename. Each part is ffprobed and
  sendVideo carries duration/width/height/supports_streaming plus a
  <=320px JPEG thumbnail frame (extracted ~5s in), otherwise Telegram
  shows 0:00 with no preview (observed 2026-12-29); probe/thumbnail
  failure falls back to plain upload. Reads token from `.secrets/telegram_bot_token` (chmod 600,
  never logged) and channel id from `.secrets/telegram_chat_id`.
- `watchdog.sh`: starts recorder + uploader if dead (pidfiles in `state/`,
  logs in `logs/`). Silent when healthy.
- `username_check.py` (owner request 2026-12-29, "kabarin kalo streamer
  ganti username"): called by watchdog.sh, throttled to one TikTok profile
  check per username per 6h. Resolves username -> stable id/secUid via the
  recorder's own tikrec-signed api-live/user/room/ path; baseline in
  `state/username-check.json` (captured 2026-12-29 for all 6 users:
  _chiara_digio_, ncldwgn_, deezheree, deezsspam, cyngkamu._,
  panggilanyasiss). Alert when username is user_not_found on 3 consecutive
  checks (~12h+ apart), resolves to a different id (name taken over), or
  uniqueId differs. Transient network/WAF/tikrec errors never count.
  Alert = `state/USERNAME_CHANGED_<user>` flag + line in
  `state/username-alerts.log` + loud `!!! USERNAME ALERT` on watchdog
  stdout (re-printed at most daily while flag exists); cron
  `omnix-watchdog` body updated to report it to Pak despite silent rule.
  To clear after a rename: update USERS in watchdog.sh, delete the flag
  file and the user's entry in state/username-check.json (new baseline is
  captured on next check). Manual check:
  `.venv/bin/python username_check.py --force <user>`.

## Part size (important)
Public Telegram Bot API upload limit is 50 MB/file, not 2 GB. Local Bot
API server deployed 2026-12-29 (below), so uploader splits at 1.9 GB.

## Per-session cap patch (2026-12-29)
`src/core/tiktok_recorder.py` automatic mode patched: `-duration` is a
per-session (room_id) allowance. Cumulative recorded seconds persist in
`state/recorded-session-<user>.json` (atomic write), so reconnects,
process restarts and host reboots do not reset it; an early disconnect
leaves only the remaining allowance. Once 2100s is reached the recorder
polls every 2 min without recording until the user is offline (2
consecutive offline checks clear the state, guarding against one
false-negative), or a new room_id appears (new session). Seeded
2026-12-29 for both then-live sessions (ncldwgn_ cap already reached;
Chiara mid-recording, old process replaced by
`restart-chiara-after-recording.sh` sentinel right after conversion so
the active recording was never killed).

## Local fix applied
`src/cookies.json` emptied to `{}` (original kept as `cookies.json.orig`):
the shipped empty `sessionid_ss` cookie made TikTok WAF return 403 from
this host; with no cookies the room lookup works. If WAF blocks return,
a real `sessionid_ss` cookie from a logged-in TikTok web session may be
needed in `src/cookies.json`.

## Cron
Cron `omnix-watchdog` runs watchdog.sh every 5 minutes (silent unless
restart fails); since 2026-12-29 it no longer restarts OmniX backend
(owner order). That restarts recorders+uploader+bot-api after host
reboots (~2h cycle).

## Manual commands
- Start now: `bash ~/workspace/tiktok-recorder/watchdog.sh`
- Live check once (no recording):
  `cd ~/workspace/tiktok-recorder/src && ../.venv/bin/python -c "from core.tiktok_api import TikTokAPI; from utils.utils import read_cookies; a=TikTokAPI(None,read_cookies()); r=a.get_room_id_from_user('_chiara_digio_'); print(r, a.is_room_alive(r) if r else False)"`
- Uploader single pass: `~/workspace/tiktok-recorder/.venv/bin/python ~/workspace/tiktok-recorder/uploader.py --once`
- Stop: kill pids in `state/recorder-<user>.pid` / `state/uploader.pid`, and
  disable the cron first or watchdog will restart them within 5 min.

## Risks
- Room lookup depends on third-party `tikrec.com` signing; if it dies,
  automatic mode cannot resolve the username (would need -room_id).
- TikTok WAF/API changes can break polling/recording; first minutes of a
  live can be missed (2-min poll). Cookies may become necessary.
- Do NOT pass `-proxy` with credentials: upstream logs the proxy URL.
  Env proxy is inherited automatically.
- Recording a third party: personal archive only; do not re-upload/sell.

## Local Bot API server (2 GB uploads) — 2026-12-29
- Built tdlib/telegram-bot-api 10.5 from source (bin/telegram-bot-api);
  gperf built to ~/tools/gperf, proxychains-ng to ~/tools/proxychains.
- Runs 127.0.0.1:8081 --local via bot-api.sh (watchdog.sh calls it).
  api-id/hash via env from .secrets (not argv).
- Direct MTProto TCP is intercepted by egress; server runs under
  proxychains4 (socks5) -> socks_bridge.py (127.0.0.1:1080) -> egress
  HTTP CONNECT proxy from $HTTPS_PROXY env. Bridge/server must be
  restarted by watchdog after host reboot so fresh proxy creds load.
- Bot logged out from public API 2026-12-29; uploader uses
  http://127.0.0.1:8081, part cap 1.9 GB, no public fallback.
  To return to public API: logOut on local server, wait, use api.telegram.org.
- Verified: local getMe ok; 57 MB sendVideo ok (message deleted after).
- Watchdog lock fd must be closed in children (9>&-) or flock is held
  forever by detached processes.
