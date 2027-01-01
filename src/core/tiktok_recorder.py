import json
import math
import time
from http.client import HTTPException
from pathlib import Path
from threading import Event, Thread

from requests import RequestException

from core.tiktok_api import TikTokAPI
from utils.logger_manager import logger
from utils.recorder_config import RecorderConfig
from utils.video_management import VideoManagement
from utils.custom_exceptions import (
    LiveNotFound,
    UserLiveError,
    TikTokRecorderError,
    TikRecUnavailableError,
)
from utils.enums import Mode, Error, TimeOut, TikTokError

_NETWORK_ERRORS = (ConnectionError, RequestException, HTTPException)
try:
    # TikTok calls go through curl_cffi; its errors do not subclass requests'.
    from curl_cffi.requests.exceptions import RequestException as CurlError

    _NETWORK_ERRORS += (CurlError,)
except ImportError:  # Termux uses plain requests
    pass

# TikTok answers some blocked or rate-limited requests with an HTML or empty
# body. curl_cffi then raises a plain JSONDecodeError, which is just as transient.
_TRANSIENT_ERRORS = _NETWORK_ERRORS + (json.JSONDecodeError,)

# Transient failures the automatic and followers loops wait out and retry.
_RETRYABLE_ERRORS = _TRANSIENT_ERRORS + (TikRecUnavailableError,)

_BLOCKED_ERRORS = tuple(
    str(e)
    for e in (
        TikTokError.COUNTRY_BLACKLISTED,
        TikTokError.COUNTRY_BLACKLISTED_AUTO_MODE,
        TikTokError.COUNTRY_BLACKLISTED_FOLLOWERS_MODE,
        TikTokError.WAF_BLOCKED,
    )
)
_proxy_hint_shown = False


def _is_tiktok_network_error(error) -> bool:
    """True if a network error (or its cause) hit TikTok, not the TikRec service."""
    while error is not None:
        if isinstance(error, TikRecUnavailableError):
            return False
        if isinstance(error, _NETWORK_ERRORS):
            return True
        error = error.__cause__ or error.__context__
    return False


def proxy_hint(proxy, error) -> None:
    """Suggest a proxy once per process when the error is one a new IP can fix."""
    global _proxy_hint_shown
    if proxy or _proxy_hint_shown:
        return

    if any(msg in str(error) for msg in _BLOCKED_ERRORS):
        reason = "TikTok is blocking your IP or country."
    elif _is_tiktok_network_error(error):
        reason = "If this keeps happening, TikTok may be rate-limiting your IP."
    else:
        return

    _proxy_hint_shown = True
    logger.info(
        f"Tip: {reason} A proxy in a country where TikTok LIVE works gives you "
        "a clean IP: -proxy http://user:pass@host:port"
    )
    logger.info(
        "Sponsored: Proxy-Seller residential & ISP proxies, 15% off with code "
        "TIKTOKREC -> https://proxy-seller.com/?partner=OK4SIKMUFTY215\n"
    )


class TikTokRecorder:
    def __init__(self, config: RecorderConfig):
        self.tiktok = TikTokAPI(proxy=config.proxy, cookies=config.cookies)

        self.url = config.url
        self.user = config.user
        self.room_id = config.room_id
        self.mode = config.mode
        self.automatic_interval = config.automatic_interval
        self.duration = config.duration
        self.output = config.output
        self.bitrate = config.bitrate
        self.ffmpeg_path = config.ffmpeg_path
        self.use_telegram = config.use_telegram
        self._proxy = config.proxy
        self._cookies = config.cookies
        # Set on Ctrl+C in followers mode to stop the recording threads.
        self._stop_event = Event()
        # Owner rule (2026-12-29): -duration is a per-live-session cap, not
        # per file. Automatic mode records only the first `duration`
        # seconds of a session (room_id), then waits for the user to go
        # offline before the next session may record again. Cumulative
        # recorded seconds per room_id persist in state/ so reconnects,
        # restarts and host reboots do not reset the allowance.
        self._session_cap = config.duration

    def _setup(self):
        """Resolve user/room data and validate prerequisites via network calls."""
        if self.mode == Mode.FOLLOWERS:
            self.check_country_blacklisted()

            self.sec_uid = self.tiktok.get_sec_uid()
            if self.sec_uid is None:
                raise TikTokRecorderError("Failed to retrieve sec_uid.")

            logger.info("Followers mode activated\n")
        else:
            if self.url:
                self.user, self.room_id = self.tiktok.get_room_and_user_from_url(
                    self.url
                )

            if not self.user:
                self.user = self.tiktok.get_user_from_room_id(self.room_id)

            if not self.room_id:
                self.room_id = self.tiktok.get_room_id_from_user(self.user)

            self.check_country_blacklisted()

            logger.info(f"USERNAME: {self.user}" + ("\n" if not self.room_id else ""))
            if self.room_id:
                logger.info(
                    f"ROOM_ID:  {self.room_id}"
                    + ("\n" if not self.tiktok.is_room_alive(self.room_id) else "")
                )

        # If proxy was used for the initial checks, switch to a direct connection
        # for the actual stream download to avoid proxy bottlenecks
        if self._proxy:
            self.tiktok = TikTokAPI(proxy=None, cookies=self._cookies)

    def run(self):
        """
        Resolves prerequisites and runs the recorder in the selected mode.

        If the mode is MANUAL, it checks if the user is currently live and
        if so, starts recording.

        If the mode is AUTOMATIC, it continuously checks if the user is live
        and if not, waits for the specified timeout before rechecking.
        If the user is live, it starts recording.

        if the mode is FOLLOWERS, it continuously checks the followers of
        the authenticated user. If any follower is live, it starts recording
        their live stream in a separate process.
        """
        self._setup()

        if self.mode == Mode.MANUAL:
            self.manual_mode()

        elif self.mode == Mode.AUTOMATIC:
            self.automatic_mode()

        elif self.mode == Mode.FOLLOWERS:
            self.followers_mode()

    def manual_mode(self, recorded_offset=0.0):
        if not self.tiktok.is_room_alive(self.room_id):
            raise UserLiveError(f"@{self.user}: {TikTokError.USER_NOT_CURRENTLY_LIVE}")

        return self.start_recording(self.user, self.room_id, recorded_offset=recorded_offset)

    # --- Per-session cap state (state/recorded-session-<user>.json) ---
    def _session_state_path(self) -> Path:
        root = Path(__file__).resolve().parents[2]
        return root / "state" / f"recorded-session-{self.user}.json"

    def _load_session_state(self) -> dict | None:
        try:
            data = json.loads(self._session_state_path().read_text())
            return data if isinstance(data, dict) and data.get("room_id") else None
        except Exception:
            return None

    def _save_session_state(self, room_id, recorded_seconds, offline_checks=0):
        path = self._session_state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "room_id": str(room_id),
                "recorded_seconds": round(float(recorded_seconds), 1),
                "offline_checks": int(offline_checks),
                "updated_at": int(time.time()),
            }))
            tmp.replace(path)
        except Exception as ex:
            logger.warning(f"Could not save session cap state: {ex}")

    def _clear_session_state(self):
        try:
            self._session_state_path().unlink(missing_ok=True)
        except Exception:
            pass

    def _note_offline(self, state):
        """Clear cap state only after 2 consecutive offline observations,
        so one transient false-negative does not reset the allowance."""
        if not state:
            return
        checks = int(state.get("offline_checks", 0)) + 1
        if checks >= 2:
            logger.info(
                "Live session ended; per-session recording cap reset "
                "for the next session."
            )
            self._clear_session_state()
        else:
            self._save_session_state(
                state["room_id"], state.get("recorded_seconds", 0), checks
            )

    def automatic_mode(self):
        while True:
            try:
                self.room_id = self.tiktok.get_room_id_from_user(self.user)
                cap = self._session_cap
                state = self._load_session_state() if cap else None
                recorded = 0.0
                if state and str(state.get("room_id")) == str(self.room_id):
                    recorded = float(state.get("recorded_seconds", 0))
                elif state and self.room_id:
                    # A different room_id is a new live session.
                    self._clear_session_state()
                    state = None

                if cap and recorded >= cap:
                    if self.room_id and self.tiktok.is_room_alive(self.room_id):
                        logger.info(
                            f"@{self.user}: {cap // 60}-minute cap for this "
                            "live session already recorded; not recording "
                            "again until the user goes offline."
                        )
                        if state.get("offline_checks"):
                            self._save_session_state(
                                self.room_id, recorded, 0
                            )
                    else:
                        self._note_offline(state)
                    logger.info(
                        f"Waiting {self.automatic_interval} minutes "
                        "before recheck\n"
                    )
                    time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)
                    continue

                # Only the remaining allowance of this session may record,
                # so an early disconnect/reconnect cannot reset the cap.
                self.duration = (cap - recorded) if cap else None
                try:
                    result = self.manual_mode(recorded_offset=recorded) or {}
                finally:
                    self.duration = cap
                elapsed = float(result.get("recorded_seconds", result.get("elapsed_seconds", 0)) or 0)
                if cap and elapsed > 0 and self.room_id:
                    total = min(cap, recorded + elapsed)
                    self._save_session_state(self.room_id, total, 0)
                    if total >= cap:
                        logger.info(
                            f"@{self.user}: {cap // 60}-minute cap reached "
                            "for this live session; will not record again "
                            "until the user goes offline."
                        )

            except (UserLiveError, LiveNotFound) as ex:
                if str(TikTokError.USER_NOT_CURRENTLY_LIVE) in str(ex):
                    state = self._load_session_state()
                    if state and (
                        not self.room_id
                        or str(state.get("room_id")) == str(self.room_id)
                    ):
                        self._note_offline(state)
                logger.info(ex)
                logger.info(
                    f"Waiting {self.automatic_interval} minutes before recheck\n"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except _RETRYABLE_ERRORS as ex:
                logger.error(
                    f"{str(ex).rstrip('.')}. Retrying in {TimeOut.CONNECTION_CLOSED} minutes"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)

    def followers_mode(self):
        active_recordings = {}  # follower -> Thread
        try:
            self._watch_followers(active_recordings)
        except KeyboardInterrupt:
            # Recording threads never see Ctrl+C, and as daemons they would die
            # with the process and leave raw files: stop them and let them convert.
            running = [t for t in active_recordings.values() if t.is_alive()]
            logger.info(f"Stopping {len(running)} recording(s)...")
            self._stop_event.set()
            for thread in running:
                thread.join()

    def _watch_followers(self, active_recordings):
        while True:
            try:
                followers = self.tiktok.get_followers_list(self.sec_uid)

                for follower in followers:
                    if follower in active_recordings:
                        if not active_recordings[follower].is_alive():
                            logger.info(f"Recording of @{follower} finished.")
                            del active_recordings[follower]
                        else:
                            continue

                    try:
                        room_id = self.tiktok.get_room_id_from_user(follower)

                        if not room_id or not self.tiktok.is_room_alive(room_id):
                            continue

                        logger.info(f"@{follower} is live. Starting recording...")

                        thread = Thread(
                            target=self.start_recording,
                            args=(follower, room_id),
                            daemon=True,
                        )
                        thread.start()
                        active_recordings[follower] = thread

                        time.sleep(2.5)

                    except TikTokRecorderError as e:
                        logger.error(f"Error while processing @{follower}: {e}")
                        continue

                    except Exception as e:
                        logger.error(
                            f"Unexpected error processing @{follower}: {e}",
                            exc_info=True,
                        )
                        continue

                print()
                logger.info(
                    f"Waiting {self.automatic_interval} minutes for the next check..."
                )
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except (UserLiveError, LiveNotFound) as ex:
                logger.info(ex)
                logger.info(
                    f"Waiting {self.automatic_interval} minutes before recheck\n"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(self.automatic_interval * TimeOut.ONE_MINUTE)

            except _RETRYABLE_ERRORS as ex:
                logger.error(
                    f"{str(ex).rstrip('.')}. Retrying in {TimeOut.CONNECTION_CLOSED} minutes"
                )
                proxy_hint(self._proxy, ex)
                time.sleep(TimeOut.CONNECTION_CLOSED * TimeOut.ONE_MINUTE)

    def _build_output_path(
        self,
        user: str,
        protocol: str = "flv",
        timestamp: str | None = None,
    ) -> str:
        timestamp = timestamp or time.strftime("%Y.%m.%d_%H-%M-%S", time.localtime())
        suffix = "_hls.ts" if protocol == "hls" else "_flv.mp4"
        filename = f"TK_{user}_{timestamp}{suffix}"
        if self.output:
            return str(Path(self.output) / filename)
        return filename

    def _download_stream(
        self,
        live_url: str,
        protocol: str,
        remaining_duration: float | None = None,
    ):
        if protocol == "hls":
            duration = remaining_duration if remaining_duration is not None else self.duration
            return VideoManagement.download_hls_stream(
                live_url,
                duration=duration,
                ffmpeg_path=self.ffmpeg_path,
                headers=self.tiktok.get_stream_headers(),
            )
        return self.tiktok.download_flv_stream(live_url)

    def _refresh_live_url(self, room_id, user, current_url: str, protocol: str) -> tuple[str, bool]:
        """Fetch a fresh stream URL of the same protocol.

        Returns (url, found_any) where found_any is True if the API returned
        at least one candidate URL. Never switches FLV <-> HLS mid-file.
        """
        try:
            fresh = self.tiktok.get_live_url_candidates(room_id, user=user) or []
        except Exception as fetch_ex:
            logger.warning(f"Fresh URL fetch failed: {fetch_ex}")
            return current_url, False

        same_proto = [
            u
            for u in fresh
            if ("hls" if self.tiktok.is_hls_url(u) else "flv") == protocol
        ]
        if same_proto:
            new_url = next((u for u in same_proto if u != current_url), same_proto[0])
            return new_url, True
        return current_url, bool(fresh)

    @staticmethod
    def _stopped_while_waiting(seconds) -> bool:
        """Wait before a retry. Ctrl+C here must still convert the recording."""
        try:
            time.sleep(seconds)
        except KeyboardInterrupt:
            logger.info("Recording stopped by user.")
            return True
        return False

    def start_recording(self, user, room_id, recorded_offset=0.0):
        """
        Start recording live
        """
        live_urls = self.tiktok.get_live_url_candidates(room_id, user=user)
        if not live_urls:
            raise LiveNotFound(TikTokError.RETRIEVE_LIVE_URL)

        min_stream_bytes = 4096
        max_consecutive_hiccups = 12
        recording_timestamp = time.strftime("%Y.%m.%d_%H-%M-%S", time.localtime())
        output = None
        first_connected_at = None
        duration_reached = False
        user_went_offline = False
        # Seconds actually received (excludes reconnect waits and dead stalls);
        # quota is recorded duration, not wall clock.
        recorded_seconds = 0.0
        hiccups = 0
        sidecar = None
        sidecar_finished = False

        def write_sidecar(finished=None, extra=0.0):
            nonlocal sidecar_finished
            if finished is not None:
                sidecar_finished = finished
            finished = sidecar_finished
            if sidecar is None:
                return
            try:
                sidecar.write_text(json.dumps({
                    "user": user, "room_id": str(room_id),
                    "started_at": int(first_connected_at or time.time()),
                    "updated_at": int(time.time()),
                    "recorded_seconds": round(
                        recorded_offset + recorded_seconds + max(0.0, extra), 1
                    ),
                    "duration_reached": duration_reached,
                    "finished": finished,
                }))
            except Exception:
                pass

        def persist_quota(extra=0.0):
            if self._session_cap:
                total = min(
                    self._session_cap,
                    recorded_offset + recorded_seconds + max(0.0, extra),
                )
                self._save_session_state(room_id, total, 0)
            write_sidecar(extra=extra)

        for index, live_url in enumerate(live_urls, start=1):
            protocol = "hls" if self.tiktok.is_hls_url(live_url) else "flv"
            output = self._build_output_path(
                user,
                protocol=protocol,
                timestamp=recording_timestamp,
            )
            Path(output).unlink(missing_ok=True)
            sidecar = Path(output).with_suffix(".session.json")
            # TK_user_ts_flv.mp4 -> TK_user_ts.session.json (matches the
            # converted TK_user_ts.mp4 sibling too)
            if sidecar.name.endswith("_flv.session.json"):
                sidecar = sidecar.with_name(sidecar.name[:-17] + ".session.json")
            write_sidecar()

            if self.duration:
                logger.info(
                    f"Started recording for {self.duration} seconds "
                    f"(stream {index}/{len(live_urls)}, {protocol.upper()})"
                )
            else:
                logger.info(
                    f"Started recording (stream {index}/{len(live_urls)}, "
                    f"{protocol.upper()})..."
                )

            buffer_size = 512 * 1024  # 512 KB buffer
            buffer = bytearray()
            bytes_written = 0

            logger.info("[PRESS CTRL + C ONCE TO STOP]")
            with open(output, "wb") as out_file:
                stop_recording = False
                start_time = None
                # How long the last connection lasted, when the server ended it.
                closed_after = None
                # Server closes in a row that came within 5 s of connecting.
                quick_closes = 0
                refresh_url = False
                offline_strikes = 0
                while not stop_recording:
                    try:
                        # Followers mode sets this on Ctrl+C and joins the
                        # thread: check it here too, not only when a chunk
                        # arrives, or a stream that sends nothing never stops.
                        if self._stop_event.is_set():
                            stop_recording = True
                            break

                        # A wait before a reconnect can use up -duration.
                        if self.duration and recorded_seconds >= self.duration:
                            duration_reached = True
                            stop_recording = True
                            break

                        if not self.tiktok.is_room_alive(room_id):
                            if (
                                self.mode == Mode.AUTOMATIC
                                and bytes_written >= min_stream_bytes
                            ):
                                offline_strikes += 1
                                if offline_strikes < 2:
                                    logger.warning(
                                        "Room check returned offline mid-recording; "
                                        "rechecking in 5s to rule out a false negative..."
                                    )
                                    stop_recording = self._stopped_while_waiting(5)
                                    continue
                            logger.info("User is no longer live. Stopping recording.")
                            user_went_offline = True
                            break
                        offline_strikes = 0

                        if closed_after is not None:
                            # Reconnect at once after one quick close, then back
                            # off (4, 8, 10 s) so a server that keeps closing
                            # can't spin the loop and the TikTok API.
                            delay = min(2**quick_closes, 10) if quick_closes > 1 else 0
                            if delay and self.duration:
                                remaining = self.duration - recorded_seconds
                                delay = math.ceil(min(delay, max(0, remaining)))
                            logger.warning(
                                f"The server closed the stream after {closed_after:.0f}s "
                                "while the user is still live. "
                                + (
                                    f"Reconnecting in {delay}s..."
                                    if delay
                                    else "Reconnecting..."
                                )
                            )
                            closed_after = None
                            if delay:
                                stop_recording = self._stopped_while_waiting(delay)
                                # Recheck -duration and the room after the wait.
                                continue

                        if refresh_url:
                            live_url, _ = self._refresh_live_url(
                                room_id, user, live_url, protocol
                            )
                            refresh_url = False

                        connected_at = time.time()
                        last_chunk_at = None
                        if start_time is None:
                            # -duration counts from the first connection,
                            # not from the last reconnect.
                            start_time = connected_at
                            if first_connected_at is None:
                                first_connected_at = connected_at
                        remaining_duration = (
                            max(1.0, self.duration - recorded_seconds)
                            if self.duration
                            else None
                        )
                        stream = self._download_stream(
                            live_url,
                            protocol,
                            remaining_duration=remaining_duration,
                        )
                        stream_ended = False
                        last_persist_at = time.time()
                        try:
                            for chunk in stream:
                                buffer.extend(chunk)
                                bytes_written += len(chunk)
                                if len(buffer) >= buffer_size:
                                    out_file.write(buffer)
                                    buffer.clear()

                                now = time.time()
                                # Log FLV stalls that recover on their own: they show
                                # whether a shorter read timeout would help (#491).
                                # HLS arrives one segment at a time, so it's skipped.
                                if (
                                    protocol == "flv"
                                    and last_chunk_at is not None
                                    and now - last_chunk_at >= 5
                                ):
                                    logger.warning(
                                        f"No data for {now - last_chunk_at:.0f}s, "
                                        "then the stream resumed."
                                    )
                                last_chunk_at = now
                                # A connection that lasts resets the backoff,
                                # however it ends.
                                if now - connected_at >= 5:
                                    quick_closes = 0
                                    hiccups = 0

                                if now - last_persist_at >= 10:
                                    last_persist_at = now
                                    persist_quota(extra=now - connected_at)
                                elapsed_time = recorded_seconds + (now - connected_at)
                                if self.duration and elapsed_time >= self.duration:
                                    duration_reached = True
                                    stop_recording = True
                                    break

                                if self._stop_event.is_set():
                                    stop_recording = True
                                    break
                            else:
                                stream_ended = True
                        finally:
                            # Only count time while media chunks actually arrived,
                            # not connection/read timeout stalls with zero data.
                            if last_chunk_at is not None:
                                recorded_seconds += max(0.0, last_chunk_at - connected_at)
                            persist_quota()
                            close_stream = getattr(stream, "close", None)
                            if close_stream:
                                close_stream()

                        if stream_ended:
                            if bytes_written < min_stream_bytes:
                                break
                            closed_after = time.time() - connected_at
                            quick_closes = quick_closes + 1 if closed_after < 5 else 0
                            refresh_url = True

                    except (_TRANSIENT_ERRORS + (RuntimeError,)) as ex:
                        if isinstance(ex, RuntimeError) and protocol != "hls":
                            logger.error(
                                f"Unexpected error during recording: {ex}",
                                exc_info=True,
                            )
                            break
                        # IncompleteRead / connection closed mid-stream: the old
                        # live_url may be stale. Fetch a fresh stream URL of the
                        # same protocol, back off 2-10s, resume the same file.
                        hiccups += 1
                        if hiccups > max_consecutive_hiccups:
                            logger.error(
                                "Too many consecutive network hiccups; "
                                "giving up this stream candidate."
                            )
                            break
                        delay = min(2**hiccups, 10)
                        logger.warning(
                            f"Network hiccup #{hiccups}: {ex}. "
                            f"Fetching fresh stream URL, retrying in {delay}s..."
                        )
                        stop_recording = self._stopped_while_waiting(delay)
                        if not stop_recording:
                            live_url, _ = self._refresh_live_url(
                                room_id, user, live_url, protocol
                            )

                    except KeyboardInterrupt:
                        logger.info("Recording stopped by user.")
                        stop_recording = True

                    except Exception as ex:
                        logger.error(
                            f"Unexpected error during recording: {ex}",
                            exc_info=True,
                        )
                        # stop_recording marks a deliberate stop (Ctrl+C,
                        # -duration); a failure may still try another URL.
                        break

                    finally:
                        if buffer:
                            out_file.write(buffer)
                            buffer.clear()
                        out_file.flush()

            if bytes_written >= min_stream_bytes or self._stop_event.is_set():
                break

            Path(output).unlink(missing_ok=True)
            if sidecar is not None:
                sidecar.unlink(missing_ok=True)
            # Ctrl+C or -duration before 4 KB arrived: no video to keep, and
            # another URL would ignore the stop.
            if stop_recording:
                logger.info(
                    "Recording stopped before any video arrived. Nothing saved."
                )
                return {
                    "recorded_seconds": recorded_seconds,
                    "elapsed_seconds": (
                        time.time() - first_connected_at
                        if first_connected_at else 0
                    ),
                    "duration_reached": duration_reached,
                }

            logger.warning(
                f"Stream {index}/{len(live_urls)} returned only {bytes_written} bytes. "
                "Trying another CDN/quality..."
            )
        else:
            raise LiveNotFound(TikTokError.RETRIEVE_LIVE_URL)

        # Only mark the sidecar finished when the session actually ended
        # (cap reached, user confirmed offline, or manual stop). Early aborts
        # stay unfinished so uploader.py waits to merge resumed fragments.
        write_sidecar(finished=(duration_reached or user_went_offline or stop_recording))
        persist_quota()
        logger.info(f"Recording finished: {Path(output).resolve()}\n")
        mp4_file = VideoManagement.convert_to_mp4(
            output, self.bitrate, self.ffmpeg_path
        )

        if self.use_telegram and mp4_file:
            # Imported here: telethon is only needed for -telegram (#502).
            # Without it, keep the MP4 and keep monitoring.
            try:
                from upload.telegram import Telegram
            except ImportError as ex:
                logger.error(
                    f"Telegram upload skipped: {ex}. "
                    "Install it with: python -m pip install telethon"
                )
                return {
                    "recorded_seconds": recorded_seconds,
                    "elapsed_seconds": (
                        time.time() - first_connected_at
                        if first_connected_at else 0
                    ),
                    "duration_reached": duration_reached,
                }

            Telegram().upload(mp4_file)

        return {
            "recorded_seconds": recorded_seconds,
            "elapsed_seconds": (
                time.time() - first_connected_at if first_connected_at else 0
            ),
            "duration_reached": duration_reached,
        }

    def check_country_blacklisted(self):
        is_blacklisted = self.tiktok.is_country_blacklisted()
        if not is_blacklisted:
            return False

        if self.room_id is None:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED)

        if self.mode == Mode.AUTOMATIC:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED_AUTO_MODE)

        elif self.mode == Mode.FOLLOWERS:
            raise TikTokRecorderError(TikTokError.COUNTRY_BLACKLISTED_FOLLOWERS_MODE)

        return is_blacklisted
