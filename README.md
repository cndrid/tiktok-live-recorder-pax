# TikTok Live Recorder (Pax setup)

Automatic TikTok live recorder that uploads recordings to a Telegram channel.
Based on [Michele0303/tiktok-live-recorder](https://github.com/Michele0303/tiktok-live-recorder)
(see `LICENSE`), with local patches for session quotas, reconnects, fragment
merging, and unattended operation on a VM that reboots roughly every 10 minutes.

## Architecture

- `src/` — upstream recorder (patched). One process per streamer, automatic
  mode, polls every 2 minutes, records the FLV stream at original resolution.
  Always run with `-no-update-check` (the upstream self-updater must never run
  unattended).
- `watchdog.sh` — starts/restarts every recorder in `USERS`, the uploader,
  and the local Telegram Bot API server. Idempotent: healthy processes are
  never restarted. Also runs `username_check.py` (rename detection, max one
  profile check per streamer per 6 hours).
- `uploader.py` — watches `recordings/`, remuxes to faststart MP4 with
  duration/thumbnail metadata, merges fragments of one session, splits at
  1.9 GB, uploads via the local Bot API server, deletes local files only
  after a verified upload.
- `bot-api.sh` + `socks_bridge.py` — local tdlib `telegram-bot-api` server
  (2 GB upload cap instead of the public Bot API's 50 MB), reached through a
  SOCKS bridge to the egress proxy.
- `oneoff.sh` — record someone once without adding them to `USERS`
  (temporary 2-hour marker, self-removing, resumed by the local guard).
- `local-guard/` — systemd timer that runs the watchdogs every 60 seconds
  with no AI/scheduled-run cost. Reinstall with `local-guard/install.sh`
  after the VM is replaced (`/etc/systemd/system` does not survive).

## Rules implemented

- **35-minute rule:** only the first 35 minutes of each live session are
  recorded (`-duration 2100`). Quota is per `room_id`, counted in recorded
  seconds (not wall clock), persisted to `state/` every 10 seconds so a
  reboot does not reset it. A new live later the same day records again.
- **Reconnect:** on a dropped FLV connection (`IncompleteRead`), fetch a
  fresh stream URL (never reuse the stale one), read-timeout 15 s, backoff
  2–10 s, keep writing to the same session.
- **Merge hold:** the uploader holds fragments of an unfinished session for
  `UPLOADER_MERGE_HOLD_SECONDS` (default 900 = 15 min) after the last
  fragment so reconnects/reboots merge into one video instead of uploading
  minute-long pieces. Merged duration must match the sum of fragments
  (tolerance 2 s / 3%); otherwise it re-encodes, and fragments are never
  deleted before a verified upload.

## Setup (secrets are NOT in this repo)

Create `.secrets/` (chmod 600) with one value per file:

```
.secrets/telegram_bot_token    # from @BotFather
.secrets/telegram_chat_id      # channel id, bot must be admin with post permission
.secrets/telegram_api_id       # from my.telegram.org
.secrets/telegram_api_hash     # from my.telegram.org
```

`src/cookies.json` is `{}` — only fill it with a logged-in TikTok session if
you need age-locked lives, and never commit the filled file.
`src/telegram.json` is an empty placeholder for the upstream Telethon path
(not used by this setup).

Runtime directories (gitignored): `recordings/`, `logs/`, `state/`,
`bot-api-data/`, `.venv/`, `bin/` (the built `telegram-bot-api` binary).

## Known bug (open, 1 Jan 2027)

A one-off recording (`muasandyy_`, 45 MB, finished 12:23 WIB) was still not
uploaded over an hour later, well past the 15-minute merge hold — expected
upload around 12:38 WIB. Suspected: uploader died in a VM reboot and did not
come back, or the session was never marked finished so the hold kept
extending. Not yet proven. Start in `uploader.py` (session-finished
detection + hold expiry) and `logs/uploader.log` / `logs/watchdog.log`.

Also known: the host VM reboots roughly every 10 minutes since 30 Dec 2026
(previously ~2 hours). Everything here is built to survive that: quota and
session state on disk, fragments merged, guards restart all processes
within about a minute.
