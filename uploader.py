#!/usr/bin/env python3
"""Upload finished TikTok recordings to a Telegram channel via Bot API.

Not Telethon: uses the bot token in .secrets/telegram_bot_token and the
channel chat id in .secrets/telegram_chat_id. Token is never logged.

Uploads go through the local Bot API server (127.0.0.1:8081, --local),
which accepts up to 2 GB per file; default part size is 1.9 GB.
The bot was logged out from the public API on 2026-12-29, so there is
no public-API fallback. Override base/part size via env if needed.
"""
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import requests

BASE = Path(__file__).resolve().parent
RECORDINGS = BASE / "recordings"
STATE = BASE / "state"
SECRETS = BASE / ".secrets"
TOKEN_FILE = SECRETS / "telegram_bot_token"
CHAT_ID_FILE = SECRETS / "telegram_chat_id"
STATE_FILE = STATE / "uploader_state.json"
MAX_PART = int(os.environ.get("TELEGRAM_MAX_PART_BYTES", "1900000000"))
API_BASE = os.environ.get("TELEGRAM_API_BASE", "http://127.0.0.1:8081")
STABLE_SECONDS = int(os.environ.get("UPLOADER_STABLE_SECONDS", "60"))
POLL_SECONDS = int(os.environ.get("UPLOADER_POLL_SECONDS", "30"))
# Hold fragments of one live session this long after the last fragment
# before merging+uploading, so a dropped/rebooted recording that resumes
# as a new file still uploads as ONE video (owner complaint 2026-12-31:
# minute-long pieces). Finished/quota-complete sessions skip the hold.
MERGE_HOLD_SECONDS = int(os.environ.get("UPLOADER_MERGE_HOLD_SECONDS", "900"))
EXTS = {".mp4", ".mkv", ".mov", ".ts", ".flv", ".webm"}


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def read_secret(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def save_state(state):
    STATE.mkdir(exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


def probe_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    return float(out.stdout.strip())


def probe_metadata(path):
    """Return {duration,width,height} ints via ffprobe, {} on failure.

    Telegram shows 0:00 and no preview when sendVideo lacks these.
    """
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=120,
        )
        data = json.loads(out.stdout)
        stream = (data.get("streams") or [{}])[0]
        meta = {}
        duration = float((data.get("format") or {}).get("duration") or 0)
        if duration > 0:
            meta["duration"] = str(int(round(duration)))
        for key in ("width", "height"):
            value = int(stream.get(key) or 0)
            if value > 0:
                meta[key] = str(value)
        return meta
    except Exception:
        return {}


def make_thumbnail(path, duration):
    """Extract a <=320px JPEG frame; return Path or None on failure."""
    try:
        seek = min(5.0, duration * 0.1) if duration else 1.0
        thumb = STATE / f"thumb-{path.stem}.jpg"
        STATE.mkdir(exist_ok=True)
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", str(seek),
             "-i", str(path), "-frames:v", "1",
             "-vf", "scale='min(320,iw)':-2", "-q:v", "4", str(thumb)],
            check=True, timeout=180,
        )
        if thumb.exists() and 0 < thumb.stat().st_size < 200_000:
            return thumb
        thumb.unlink(missing_ok=True)
    except Exception:
        pass
    return None


def moov_before_mdat(path):
    """True if MP4 moov box sits before mdat (faststart / seekable)."""
    try:
        with open(path, "rb") as fh:
            while True:
                header = fh.read(8)
                if len(header) < 8:
                    return False
                size = int.from_bytes(header[:4], "big")
                box = header[4:8]
                if box == b"moov":
                    return True
                if box == b"mdat":
                    return False
                if size == 1:
                    size = int.from_bytes(fh.read(8), "big")
                    fh.seek(size - 16, 1)
                elif size == 0:
                    return False
                else:
                    fh.seek(size - 8, 1)
    except OSError:
        return False


def remux_seekable(path):
    """Remux to proper faststart MP4 so Telegram shows duration/seeks.

    Raw *_flv.mp4 from the recorder (especially after a host reboot cut
    conversion short) lacks duration/moov placement: Telegram showed
    0:00 and seeking failed (owner report 2026-12-29). Stream-copy
    first; re-encode only if copy fails or duration stays unknown.
    Returns path to remuxed file in state/remuxed/.
    """
    out_dir = STATE / "remuxed"
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = path.stem[:-4] if path.stem.endswith("_flv") else path.stem
    out = out_dir / f"{stem}.mp4"
    if out.exists() and out.stat().st_mtime >= path.stat().st_mtime:
        meta = probe_metadata(out)
        if "duration" in meta and moov_before_mdat(out):
            return out
    tmp = out_dir / f".{stem}.tmp.mp4"
    attempts = [
        ["ffmpeg", "-y", "-v", "error", "-fflags", "+genpts",
         "-i", str(path), "-map", "0:v:0", "-map", "0:a?",
         "-c", "copy", "-avoid_negative_ts", "make_zero",
         "-movflags", "+faststart", str(tmp)],
        ["ffmpeg", "-y", "-v", "error", "-fflags", "+genpts",
         "-i", str(path), "-map", "0:v:0", "-map", "0:a?",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
         "-avoid_negative_ts", "make_zero",
         "-movflags", "+faststart", str(tmp)],
    ]
    for i, cmd in enumerate(attempts):
        try:
            subprocess.run(cmd, check=True, timeout=7200)
            meta = probe_metadata(tmp)
            if "duration" in meta and moov_before_mdat(tmp):
                tmp.replace(out)
                log(f"remuxed {path.name} -> {out.name} "
                    f"({'copy' if i == 0 else 're-encode'}, "
                    f"duration={meta['duration']}s faststart=yes)")
                return out
            log(f"remux attempt {i} for {path.name} lacked "
                f"duration/faststart (meta={meta}), trying next")
        except Exception as exc:
            log(f"remux attempt {i} failed for {path.name}: "
                f"{type(exc).__name__}")
        tmp.unlink(missing_ok=True)
    raise RuntimeError(f"remux failed for {path.name}; not uploading raw")


def split_file(path):
    """Split into <=MAX_PART parts with ffmpeg stream copy. Returns [paths]."""
    size = path.stat().st_size
    if size <= MAX_PART:
        return [path]
    duration = probe_duration(path)
    # Aim a bit under the cap; keyframe alignment can overshoot slightly.
    seg = max(5.0, duration * (MAX_PART * 0.75) / size)
    parts_dir = STATE / "parts" / path.stem
    parts_dir.mkdir(parents=True, exist_ok=True)
    for old in parts_dir.glob("part*"):
        old.unlink()
    pattern = str(parts_dir / "part%03d.mp4")
    log(f"splitting {path.name} ({size} bytes, {duration:.0f}s) "
        f"into ~{seg:.0f}s parts")
    for shrink in (1.0, 0.6, 0.35):
        for old in parts_dir.glob("part*"):
            old.unlink()
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-fflags", "+genpts",
             "-i", str(path), "-c", "copy",
             "-f", "segment", "-segment_time", str(max(2.0, seg * shrink)),
             "-reset_timestamps", "1",
             "-segment_format_options", "movflags=+faststart", pattern],
            check=True, timeout=3600,
        )
        parts = sorted(parts_dir.glob("part*.mp4"))
        if parts and all(p.stat().st_size <= MAX_PART for p in parts):
            return parts
        log(f"parts over cap at shrink={shrink}, retrying smaller")
    if not parts:
        raise RuntimeError(f"split produced no parts for {path.name}")
    log("WARNING parts still over cap after retries (keyframe interval?)")
    return parts


def upload_part(token, chat_id, part, caption):
    """Upload one part; sendVideo first for mp4, sendDocument fallback."""
    methods = []
    if part.suffix.lower() == ".mp4":
        methods.append(("sendVideo", "video"))
    methods.append(("sendDocument", "document"))
    meta = probe_metadata(part)
    thumb = None
    if methods[0][0] == "sendVideo":
        thumb = make_thumbnail(
            part, float(meta["duration"]) if "duration" in meta else 0)
    log(f"metadata {part.name}: {meta or 'none'} "
        f"thumbnail={'yes' if thumb else 'no'}")
    last_err = "unknown"
    for attempt in range(1, 6):
        for method, field in methods:
            try:
                with open(part, "rb") as fh:
                    session = requests.Session()
                    session.trust_env = False  # local server, no egress proxy
                    form = {"chat_id": chat_id, "caption": caption[:1024],
                            "supports_streaming": "true"}
                    files = {field: (part.name, fh, "video/mp4")}
                    thumb_fh = None
                    if method == "sendVideo":
                        form.update(meta)
                        if thumb:
                            thumb_fh = open(thumb, "rb")
                            files["thumbnail"] = (thumb.name, thumb_fh,
                                                  "image/jpeg")
                    try:
                        resp = session.post(
                            f"{API_BASE}/bot{token}/{method}",
                            data=form, files=files,
                            timeout=(30, 1800),
                        )
                    finally:
                        if thumb_fh:
                            thumb_fh.close()
                data = resp.json()
                if resp.status_code == 200 and data.get("ok"):
                    return True
                last_err = f"{method} HTTP {resp.status_code}: " \
                           f"{str(data.get('description', ''))[:200]}"
                if resp.status_code == 429:
                    wait = int((data.get("parameters") or {})
                               .get("retry_after", 30))
                    log(f"rate limited, waiting {wait}s")
                    time.sleep(min(wait, 600))
                    break
                # 4xx other than 429: try next method, don't retry same.
                if 400 <= resp.status_code < 500:
                    continue
            except requests.RequestException as exc:
                # Never log the exception text: it can contain the URL/token.
                last_err = f"{method} {type(exc).__name__}"
        log(f"upload attempt {attempt} failed for {part.name}: {last_err}")
        if attempt < 5:
            time.sleep(min(30 * attempt, 300))
    log(f"GIVING UP for now on {part.name}: {last_err}")
    return False


def process_file(token, chat_id, path, state, cleanup=None, caption_stem=None):
    key = f"{path.name}:{path.stat().st_size}"
    done = set(state.get(key, []))
    # Never upload raw: remux to seekable faststart MP4 first, then split
    # the remuxed file (parts get faststart via segment options).
    remuxed = remux_seekable(path)
    parts = split_file(remuxed)
    # Verify each part seekable; remux any part lacking duration/moov.
    verified = []
    for part in parts:
        if part == remuxed or ("duration" in probe_metadata(part)
                                and moov_before_mdat(part)):
            verified.append(part)
        else:
            verified.append(remux_seekable(part))
    parts = verified
    total = len(parts)
    for i, part in enumerate(parts, 1):
        if i in done:
            continue
        # Filename: TK_<username>_<date>_<time>[_flv].mp4
        user = path.stem[3:].rsplit("_20", 1)[0] if path.stem.startswith("TK_") else ""
        stem = caption_stem or path.stem
        caption = (f"@{user} live — {stem}" if user else stem) + \
                  (f" (bagian {i}/{total})" if total > 1 else "")
        log(f"uploading {part.name} ({part.stat().st_size} bytes) "
            f"part {i}/{total} of {path.name}")
        uploaded = upload_part(token, chat_id, part, caption)
        (STATE / f"thumb-{part.stem}.jpg").unlink(missing_ok=True)
        if not uploaded:
            state[key] = sorted(done)
            save_state(state)
            return False
        done.add(i)
        state[key] = sorted(done)
        save_state(state)
    # All parts uploaded: clean up local copies.
    if total > 1:
        for part in parts:
            part.unlink(missing_ok=True)
        try:
            parts[0].parent.rmdir()
        except OSError:
            pass
    path.unlink(missing_ok=True)
    remuxed.unlink(missing_ok=True)
    for extra in (cleanup or []):
        Path(extra).unlink(missing_ok=True)
    state.pop(key, None)
    save_state(state)
    log(f"done {path.name}: {total} part(s) uploaded, local deleted")
    return True


def sidecar_for(path):
    """Session sidecar written by recorder: TK_user_ts.session.json."""
    stem = path.stem[:-4] if path.stem.endswith("_flv") else path.stem
    sc = path.with_name(stem + ".session.json")
    try:
        data = json.loads(sc.read_text())
        return sc, data if isinstance(data, dict) else {}
    except Exception:
        return sc, {}


def merge_fragments(paths):
    """Merge same-session fragments into one faststart MP4. Returns Path."""
    remuxed = [remux_seekable(p) for p in paths]
    if len(remuxed) == 1:
        return remuxed[0]
    stem = paths[0].stem[:-4] if paths[0].stem.endswith("_flv") else paths[0].stem
    out = STATE / "remuxed" / f"{stem}_merged.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    listfile = STATE / "remuxed" / f".{stem}.concat.txt"
    listfile.write_text("".join(
        f"file '{str(r).replace(chr(39), chr(39)+chr(92)+chr(39)+chr(39))}'\n"
        for r in remuxed))
    tmp = out.with_name(f".{stem}.merged.tmp.mp4")
    attempts = [
        ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
         "-i", str(listfile), "-c", "copy",
         "-movflags", "+faststart", str(tmp)],
    ]
    # Re-encode fallback via concat filter (handles codec/resolution drift)
    inputs = []
    for r in remuxed:
        inputs += ["-i", str(r)]
    # Normalize timebase/SAR/timestamps per input: raw FLV fragments can
    # carry mismatched timebases that break plain concat.
    # Normalize size too: fragments of one session can switch resolution
    # mid-live (observed 720x1280 -> 640x1280, 2027-01-01), which the
    # concat filter rejects. Scale all to the first fragment's size.
    first_meta = probe_metadata(remuxed[0])
    tw = int(first_meta.get("width") or 720)
    th = int(first_meta.get("height") or 1280)
    filt = "".join(
        f"[{i}:v]scale={tw}:{th}:flags=lanczos,settb=AVTB,setsar=1,fps=30[v{i}];"
        f"[{i}:a]aresample=async=1:first_pts=0[a{i}];"
        for i in range(len(remuxed))) + \
        "".join(f"[v{i}][a{i}]" for i in range(len(remuxed))) + \
        f"concat=n={len(remuxed)}:v=1:a=1[v][a]"
    attempts.append(
        ["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", filt,
         "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset",
         "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-b:a", "128k", "-movflags", "+faststart", str(tmp)])
    # Expected duration = sum of fragment durations. The concat demuxer
    # can exit 0 after a demux error (Invalid NAL / h264_mp4toannexb)
    # leaving only the first fragment (observed 2026-12-31: 5 fragments
    # totalling 393s merged to 80s and uploaded truncated). A merged
    # file whose duration does not match the sum is rejected and the
    # next attempt (re-encode) runs; fragments are never deleted until
    # a verified merge uploads (cleanup happens in process_file).
    expected = sum(probe_duration(r) for r in remuxed)
    tolerance = max(2.0, expected * 0.03)
    try:
        for i, cmd in enumerate(attempts):
            try:
                subprocess.run(cmd, check=True, timeout=7200)
                meta = probe_metadata(tmp)
                got = probe_duration(tmp)
                if ("duration" in meta and moov_before_mdat(tmp)
                        and expected > 0
                        and abs(got - expected) <= tolerance):
                    tmp.replace(out)
                    log(f"merged {len(paths)} fragments -> {out.name} "
                        f"({'copy' if i == 0 else 're-encode'}, "
                        f"duration={meta['duration']}s "
                        f"expected={expected:.0f}s)")
                    return out
                log(f"merge attempt {i} rejected: duration={got:.0f}s "
                    f"expected={expected:.0f}s "
                    f"(tolerance={tolerance:.0f}s), trying next")
            except Exception as exc:
                log(f"merge attempt {i} failed: {type(exc).__name__}")
            tmp.unlink(missing_ok=True)
    finally:
        listfile.unlink(missing_ok=True)
    raise RuntimeError(f"merge failed for {stem}")


def group_fragments(ready):
    """Group ready files by live session (sidecar room_id), else by user
    + start-time proximity for legacy fragments without sidecars.
    Returns list of (paths, complete_bool)."""
    import re
    groups = {}
    order = []
    for path in ready:
        sc, data = sidecar_for(path)
        if data.get("room_id"):
            key = ("room", data.get("user", ""), str(data["room_id"]))
        else:
            m = re.match(r"TK_(.+)_(\d{4}\.\d{2}\.\d{2})_(\d{2})-(\d{2})-(\d{2})", path.stem)
            user = m.group(1) if m else path.stem
            # 40-minute bucket: fragments of one 35-min session chain here;
            # a later session same user lands in a later bucket unless it
            # starts within the same bucket (accepted legacy risk).
            bucket = ""
            if m:
                mins = int(m.group(3)) * 60 + int(m.group(4))
                bucket = f"{m.group(2)}:{mins // 40}"
            key = ("legacy", user, bucket)
        if key not in groups:
            groups[key] = {"paths": [], "complete": False}
            order.append(key)
        groups[key]["paths"].append(path)
        if data.get("finished") or data.get("duration_reached"):
            groups[key]["complete"] = True
    return [(sorted(groups[k]["paths"]), groups[k]["complete"]) for k in order]


def stable_files(seen):
    now = time.time()
    ready = []
    current = {}
    for path in sorted(RECORDINGS.iterdir()) if RECORDINGS.exists() else []:
        if path.suffix.lower() not in EXTS or not path.is_file():
            continue
        st = path.stat()
        sig = (st.st_size, int(st.st_mtime))
        # Seed first-seen with the file's mtime, not uploader start:
        # after a VM reboot the uploader restarts with an empty `seen`,
        # and a fragment finished an hour ago must be ready at once
        # (its mtime already proves stability), not after another
        # STABLE_SECONDS. A growing file keeps a fresh mtime, so it
        # still waits. (muasandyy_ held 2027-01-01: reboot killed the
        # recorder mid-reconnect and the uploader never came back.)
        current[path.name] = (sig, seen.get(path.name, (sig, now))[1]
                              if seen.get(path.name, (None,))[0] == sig
                              else min(now, st.st_mtime))
        if st.st_size > 10240 and now - current[path.name][1] >= STABLE_SECONDS:
            ready.append(path)
    return ready, current


def main():
    once = "--once" in sys.argv
    STATE.mkdir(exist_ok=True)
    RECORDINGS.mkdir(exist_ok=True)
    lock = open(STATE / "uploader.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another uploader is running; exiting")
        return 0
    seen = {}
    while True:
        token = read_secret(TOKEN_FILE)
        chat_id = read_secret(CHAT_ID_FILE)
        if not token or not chat_id:
            log("waiting for bot token / chat_id in .secrets "
                f"(token={'set' if token else 'MISSING'}, "
                f"chat_id={'set' if chat_id else 'MISSING'})")
            if once:
                return 0
            time.sleep(POLL_SECONDS)
            continue
        ready, seen = stable_files(seen)
        state = load_state()
        # Drop raw duplicates first (converted sibling wins), as before.
        filtered = []
        ready_set = set(ready)
        for path in ready:
            if path.name.endswith("_flv.mp4"):
                sibling = path.with_name(path.name[:-8] + ".mp4")
                if sibling in ready_set:
                    log(f"skipping raw duplicate {path.name} "
                        f"(converted {sibling.name} exists), deleting raw")
                    path.unlink(missing_ok=True)
                    continue
                if sibling.exists():
                    # Conversion to sibling .mp4 is still in progress; wait.
                    continue
            filtered.append(path)
        for paths, complete in group_fragments(filtered):
            newest = max(p.stat().st_mtime for p in paths)
            if not complete and time.time() - newest < MERGE_HOLD_SECONDS:
                # Session may resume (hiccup/reboot) as another fragment.
                continue
            path = paths[0]
            try:
                if len(paths) == 1:
                    cleanup = [sidecar_for(path)[0]]
                    process_file(token, chat_id, path, state, cleanup=cleanup)
                else:
                    merged = merge_fragments(paths)
                    cleanup = list(paths) + [sidecar_for(p)[0] for p in paths]
                    stem = path.stem[:-4] if path.stem.endswith("_flv") else path.stem
                    # Upload merged as canonical file; fragments deleted
                    # only after upload succeeds (cleanup in process_file).
                    if process_file(token, chat_id, merged, state,
                                    cleanup=cleanup, caption_stem=stem):
                        log(f"merged session uploaded: {len(paths)} fragments")
            except Exception as exc:
                log(f"error processing {[p.name for p in paths]}: "
                    f"{type(exc).__name__}: {str(exc)[:300]}")
        if once:
            return 0
        time.sleep(POLL_SECONDS)
        continue
        for path in ready:
            # Recorder leaves raw *_flv.mp4 plus converted *.mp4 sibling;
            # upload only the converted one (duplicate observed 2026-12-29).
            if path.name.endswith("_flv.mp4"):
                sibling = path.with_name(path.name[:-8] + ".mp4")
                if sibling.exists():
                    log(f"skipping raw duplicate {path.name} "
                        f"(converted {sibling.name} exists), deleting raw")
                    path.unlink(missing_ok=True)
                    continue
                # No converted sibling yet: conversion may still run.
                # Wait 10 min after last write; if none appears, upload
                # the raw file so a failed conversion loses nothing.
                if time.time() - path.stat().st_mtime < 600:
                    continue
            try:
                process_file(token, chat_id, path, state)
            except Exception as exc:
                log(f"error processing {path.name}: "
                    f"{type(exc).__name__}: {str(exc)[:300]}")
        if once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
