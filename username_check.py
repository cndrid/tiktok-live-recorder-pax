#!/usr/bin/env python3
"""Username-change detection for tracked TikTok streamers.

Called by watchdog.sh (cron, every 5 min) but throttled: each username is
actually resolved against TikTok at most once per CHECK_INTERVAL (6h).
Resolution reuses the recorder's own path: tikrec.com signs an
api-live/user/room/ URL, whose JSON carries data.user.{id,secUid,uniqueId}.
The numeric id / secUid are stable across username changes, so we store a
baseline per username in state/username-check.json and alert when:
  - the username stops resolving (statusCode 19881007 user_not_found)
    on NOT_FOUND_THRESHOLD consecutive checks (separate, throttled checks,
    so ~12h+ apart), or
  - it resolves to a different id/secUid (name taken by someone else), or
  - it resolves but uniqueId differs from the tracked name.
Transient network / WAF / tikrec failures never count toward an alert.

Alert = line in state/username-alerts.log + flag file
state/USERNAME_CHANGED_<user> + a loud stdout line (watchdog stdout is what
the cron agent sees). Re-printed at most once per ALERT_REPRINT_INTERVAL
while the flag exists. Clear by updating USERS in watchdog.sh and deleting
the flag file + the user's entry in state/username-check.json.
"""
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "src"))

STATE_FILE = os.path.join(BASE, "state", "username-check.json")
ALERT_LOG = os.path.join(BASE, "state", "username-alerts.log")
CHECK_INTERVAL = 6 * 3600
NOT_FOUND_THRESHOLD = 3
ALERT_REPRINT_INTERVAL = 24 * 3600


def now_iso(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(ts or time.time()))


def load_state():
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def flag_path(user):
    return os.path.join(BASE, "state", f"USERNAME_CHANGED_{user}")


def raise_alert(state, user, detail):
    entry = state.setdefault(user, {})
    line = f"[{now_iso()}] USERNAME ALERT @{user}: {detail}"
    with open(ALERT_LOG, "a") as f:
        f.write(line + "\n")
    with open(flag_path(user), "w") as f:
        f.write(line + "\n")
        f.write("Kemungkinan streamer ganti username / akun hilang / username diambil orang lain.\n")
        f.write("Tindak lanjut: cek username baru, update USERS di watchdog.sh, "
                "lalu hapus file flag ini dan entri user di state/username-check.json.\n")
    entry["alerted_at"] = time.time()
    entry["alert_detail"] = detail
    entry["alert_printed_at"] = time.time()
    print("!!! " + line, flush=True)


def resolve(api, user):
    """Return ('ok', {id,sec_uid,unique_id,nickname}) | ('not_found', msg)
    | ('error', msg). Only an explicit user_not_found counts as not_found."""
    try:
        signed_url = api._tikrec_get_room_id_signed_url(user)
        response = api.http_client.get(signed_url, timeout=15)
    except Exception as e:  # network, tikrec down, timeout -> transient
        return "error", f"{type(e).__name__}: {e}"
    text = response.text or ""
    if response.status_code != 200 or not text or "Please wait" in text:
        return "error", f"http {response.status_code} (WAF/transient)"
    try:
        data = response.json()
    except Exception:
        return "error", "non-JSON response (WAF/transient)"
    if data.get("statusCode") == 19881007 or data.get("message") == "user_not_found":
        return "not_found", "user_not_found (19881007)"
    if data.get("statusCode") not in (0, None):
        return "error", f"statusCode={data.get('statusCode')} {data.get('message')}"
    u = ((data.get("data") or {}).get("user")) or {}
    if not u.get("id"):
        return "error", "response without user.id"
    return "ok", {
        "id": str(u.get("id")),
        "sec_uid": u.get("secUid"),
        "unique_id": u.get("uniqueId"),
        "nickname": u.get("nickname"),
    }


def main():
    force = "--force" in sys.argv
    users = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not users:
        print("usage: username_check.py [--force] user [user...]", file=sys.stderr)
        return 2
    os.makedirs(os.path.join(BASE, "state"), exist_ok=True)
    state = load_state()
    now = time.time()

    due = []
    for user in users:
        entry = state.setdefault(user, {})
        # Re-surface an existing unacknowledged alert (throttled) even when
        # no fresh check is due, so the cron agent cannot miss it.
        if os.path.exists(flag_path(user)) and \
                now - entry.get("alert_printed_at", 0) >= ALERT_REPRINT_INTERVAL:
            entry["alert_printed_at"] = now
            print(f"!!! USERNAME ALERT (belum ditindaklanjuti) @{user}: "
                  f"{entry.get('alert_detail', 'lihat state/USERNAME_CHANGED_' + user)}",
                  flush=True)
        if force or now - entry.get("last_check", 0) >= CHECK_INTERVAL:
            due.append(user)
    if not due:
        save_state(state)
        return 0

    from core.tiktok_api import TikTokAPI
    from utils.utils import read_cookies
    api = TikTokAPI(None, read_cookies())

    for user in due:
        entry = state.setdefault(user, {})
        entry["last_check"] = now
        status, info = resolve(api, user)
        entry["last_status"] = status
        if status == "ok":
            entry["not_found_streak"] = 0
            entry["last_ok"] = now
            baseline_id = entry.get("id")
            if not baseline_id:
                entry.update(info)
                entry["baseline_at"] = now_iso(now)
                print(f"[username-check] baseline @{user}: id={info['id']} "
                      f"nickname={info['nickname']!r}", flush=True)
            elif info["id"] != baseline_id or \
                    (entry.get("sec_uid") and info["sec_uid"] != entry["sec_uid"]):
                if not os.path.exists(flag_path(user)):
                    raise_alert(state, user,
                                f"username sekarang milik akun lain "
                                f"(id lama {baseline_id}, id baru {info['id']}, "
                                f"nickname baru {info['nickname']!r}) — "
                                f"streamer asli kemungkinan ganti username")
            elif info["unique_id"] and info["unique_id"].lower() != user.lower():
                if not os.path.exists(flag_path(user)):
                    raise_alert(state, user,
                                f"akun yang sama (id {baseline_id}) sekarang "
                                f"ber-username @{info['unique_id']}")
            else:
                entry["nickname"] = info["nickname"]
        elif status == "not_found":
            entry["not_found_streak"] = entry.get("not_found_streak", 0) + 1
            print(f"[username-check] @{user} not_found "
                  f"({entry['not_found_streak']}/{NOT_FOUND_THRESHOLD})", flush=True)
            if entry["not_found_streak"] >= NOT_FOUND_THRESHOLD and \
                    not os.path.exists(flag_path(user)):
                raise_alert(state, user,
                            f"username tidak ditemukan {entry['not_found_streak']}x "
                            f"berturut-turut (baseline id {entry.get('id')}, "
                            f"nickname terakhir {entry.get('nickname')!r}) — "
                            f"kemungkinan ganti username / akun dihapus")
        else:  # transient error: never counts toward alert, retry next cycle
            entry["last_error"] = info
            print(f"[username-check] @{user} transient error: {info}", flush=True)
        save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
