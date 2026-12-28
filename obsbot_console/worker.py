"""Shared single-ffmpeg cross-platform -> MJPEG preview worker (stdlib only)."""

from __future__ import annotations

import subprocess
import threading
import time
from typing import Any, Callable

from .config import CameraSlotConfig, ConsoleConfig
from .platform_media import (
    build_ffmpeg_input_args,
    detect_capture_backend,
    ensure_macos_capture_helper,
    list_capture_devices,
    resolve_device,
)

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"
HEADER_LIMIT = 40


def _frame_time(prefix: bytes) -> float | None:
    """Only accept native PTS in the same host clock domain as monotonic()."""
    if prefix.startswith(b"PTS ") and prefix.endswith(b"\n"):
        try:
            pts = float(prefix[4:-1])
        except ValueError:
            return None
        if abs(time.monotonic() - pts) < 2:
            return pts
    return None


def list_avfoundation_devices(ffmpeg_bin: str) -> dict[str, Any]:
    """Backwards-compatible alias for cross-platform capture device listing."""
    return list_capture_devices(ffmpeg_bin)


def resolve_device_index(
    devices: list[dict[str, Any]],
    preferred_name: str,
    fallback_substr: str = "OBSBOT",
    preferred_index: int | None = None,
    occurrence: int = 0,
) -> int | None:
    dev = resolve_device(
        devices,
        preferred_name,
        fallback_substr=fallback_substr,
        preferred_index=preferred_index,
        occurrence=occurrence,
    )
    return dev["index"] if dev is not None else None


class StreamMjpegWorker:
    """Runs one shared ffmpeg capture process and fans out the latest JPEG frame."""

    def __init__(self, cfg: ConsoleConfig, slot: CameraSlotConfig | None = None, occurrence: int = 0):
        self.cfg = cfg
        self.slot = slot
        self._occurrence = occurrence
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._gen: int = 0
        self._subscribers = 0
        self._frame_sinks: list[Callable[[bytes, float | None], None]] = []
        self._last_client_ts = 0.0
        self._frame: bytes = b""
        self._frame_seq: int = 0
        self._frame_ts: float = 0.0
        self._fps_est: float = 0.0
        self._last_error: str | None = None
        self._running = False
        self._restarting = False
        self._backoff_sec = 0.8
        self._video_idx: int | None = None
        self._force_ffmpeg_fallback = False
        self._force_device_rescan = False

    @property
    def camera_id(self) -> str:
        return self.slot.id if self.slot else "cam1"

    def _quality_name(self) -> str:
        return self.slot.quality if self.slot else self.cfg.quality

    def _quality_spec(self) -> dict[str, Any]:
        return self.slot.quality_spec() if self.slot else self.cfg.quality_spec()

    def _mjpeg_quality(self) -> int:
        return self.slot.mjpeg_quality if self.slot else self.cfg.mjpeg_quality

    def _video_device_name(self) -> str:
        return self.slot.video_device_name if self.slot else self.cfg.video_device_name

    def _preferred_video_index(self) -> int | None:
        return self.slot.video_index if self.slot else None

    def _preferred_video_device_id(self) -> str | None:
        return (self.slot.video_device_id or None) if self.slot else None

    def status(self) -> dict[str, Any]:
        with self._lock:
            spec = self._quality_spec()
            return {
                "camera_id": self.camera_id,
                "running": self._running,
                "restarting": self._restarting,
                "subscribers": self._subscribers,
                "quality": self._quality_name(),
                "resolution": f"{spec['width']}x{spec['height']}",
                "target_fps": spec["fps"],
                "fps_actual": round(self._fps_est, 1),
                "frame_seq": self._frame_seq,
                "frame_age_sec": round(time.time() - self._frame_ts, 2) if self._frame_ts else None,
                "video_index": self._video_idx,
                "last_error": self._last_error,
            }

    def start(self) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._last_client_ts = time.time()
                if self._running:
                    return
                self._stop_event.clear()
                self._last_error = None
                self._running = True
                self._restarting = False
                self._gen += 1
                gen = self._gen
                self._thread = threading.Thread(
                    target=self._run_loop,
                    args=(gen,),
                    name=f"obsbot-mjpeg-{self.camera_id}",
                    daemon=True,
                )
                self._thread.start()

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[bytes] | None) -> None:
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe:
                try:
                    pipe.close()
                except Exception:
                    pass

    def stop(self, keep_restarting: bool = False) -> None:
        with self._lifecycle_lock:
            with self._lock:
                self._gen += 1
                self._stop_event.set()
                self._restarting = keep_restarting
                proc = self._proc
                t = self._thread
            self._terminate_proc(proc)
            if t and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=3.0)
            with self._lock:
                self._running = False
                self._proc = None
                if not keep_restarting:
                    self._restarting = False
                self._cond.notify_all()

    def restart(self) -> None:
        with self._lock:
            had_proc = self._proc is not None and self._proc.poll() is None
            self._backoff_sec = 0.8
        self.stop(keep_restarting=True)
        # Only pause briefly if an active capture process was just terminated (macOS CoreMediaIO lock release)
        if had_proc:
            time.sleep(0.2)
        self.start()

    def subscribe(self):
        with self._lock:
            self._subscribers += 1
            self._last_client_ts = time.time()
        self.start()

    def unsubscribe(self):
        with self._lock:
            self._subscribers = max(0, self._subscribers - 1)
            self._last_client_ts = time.time()

    def add_frame_sink(self, sink: Callable[[bytes, float | None], None]) -> None:
        with self._lock:
            if sink not in self._frame_sinks:
                self._frame_sinks.append(sink)

    def remove_frame_sink(self, sink: Callable[[bytes, float | None], None]) -> None:
        with self._lock:
            if sink in self._frame_sinks:
                self._frame_sinks.remove(sink)

    def wait_next_frame(self, last_seq: int, timeout: float = 5.0) -> tuple[int, bytes]:
        with self._cond:
            self._last_client_ts = time.time()
            deadline = time.time() + timeout
            while self._frame_seq <= last_seq and (self._running or self._restarting):
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            return self._frame_seq, self._frame

    def get_latest_frame(self, max_age: float = 3.0) -> bytes | None:
        with self._lock:
            if self._frame and (time.time() - self._frame_ts) <= max_age:
                return self._frame
        return None

    def _build_cmd(self, video_dev: dict[str, Any], backend: str | None = None) -> list[str]:
        spec = self._quality_spec()
        be = backend or detect_capture_backend()
        # On macOS, prefer native AVCaptureDevice(uniqueID:) helper so identical-name cameras
        # never collide due to ffmpeg avfoundation's unstable index ordering / atoi("0x...") == 0 bug.
        if be == "avfoundation" and video_dev.get("unique_id") and not self._force_ffmpeg_fallback:
            helper = ensure_macos_capture_helper()
            if helper:
                jq = max(0.45, min(0.95, 1.0 - self._mjpeg_quality() * 0.04))
                return [
                    helper,
                    "--frame-times",
                    "--unique-id", str(video_dev["unique_id"]),
                    "--width", str(spec["width"]),
                    "--height", str(spec["height"]),
                    "--fps", str(spec["fps"]),
                    "--jpeg-quality", f"{jq:.2f}",
                ]
        input_args = build_ffmpeg_input_args(
            backend=be,
            video_dev=video_dev,
            audio_dev=None,
            width=spec["width"],
            height=spec["height"],
            fps=spec["fps"],
        )
        return [
            self.cfg.resolved_ffmpeg(),
            "-hide_banner",
            "-loglevel", "warning",
            *input_args,
            "-fps_mode", "passthrough",
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "-q:v", str(self._mjpeg_quality()),
            "pipe:1",
        ]

    def _run_loop(self, gen: int) -> None:
        ffmpeg_bin = self.cfg.resolved_ffmpeg()
        local_proc: subprocess.Popen[bytes] | None = None
        got_any_frame = False
        used_native_helper = False
        try:
            devs = list_capture_devices(ffmpeg_bin, force=self._force_device_rescan)
            self._force_device_rescan = False
            with self._lock:
                if self._stop_event.is_set() or gen != self._gen:
                    return
            backend = devs.get("backend") or detect_capture_backend()
            pref_vidx = self._preferred_video_index()
            pref_vid = self._preferred_video_device_id()
            if self.slot is not None and pref_vidx is None and not pref_vid:
                self._force_device_rescan = True
                with self._lock:
                    self._last_error = f"Camera '{self.camera_id}' is disconnected (waiting for USB hot-plug)"
                    self._running = False
                    self._cond.notify_all()
                return
            vdev = resolve_device(
                devs["video"],
                self._video_device_name(),
                preferred_index=pref_vidx,
                occurrence=self._occurrence,
                preferred_device_id=pref_vid,
                strict_device_id=bool(self.slot is not None and pref_vid),
            )
            if vdev is None:
                self._force_device_rescan = True
                with self._lock:
                    self._last_error = f"Video device '{self._video_device_name()}' not found via {ffmpeg_bin} ({backend})"
                    self._running = False
                    self._cond.notify_all()
                return
            with self._lock:
                self._video_idx = vdev["index"]

            cmd = self._build_cmd(vdev, backend=backend)
            used_native_helper = "_macos_capture" in str(cmd[0])
            local_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            with self._lock:
                if self._stop_event.is_set() or gen != self._gen:
                    return
                self._proc = local_proc
                self._frame_ts = time.time()

            # Drain stderr in background so ffmpeg can never deadlock on a full pipe buffer
            stderr_tail: list[str] = []
            def _drain_stderr(p: subprocess.Popen[bytes]) -> None:
                if not p.stderr:
                    return
                try:
                    for raw_line in p.stderr:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line:
                            stderr_tail.append(line)
                            if len(stderr_tail) > 10:
                                stderr_tail.pop(0)
                except Exception:
                    pass
            threading.Thread(
                target=_drain_stderr,
                args=(local_proc,),
                name=f"obsbot-ffmpeg-stderr-{self.camera_id}",
                daemon=True,
            ).start()

            # Stall watchdog: terminate stalled ffmpeg if no new frame for 8s while subscribed
            def _watchdog(p: subprocess.Popen[bytes], my_gen: int) -> None:
                while not self._stop_event.is_set() and p.poll() is None:
                    time.sleep(1.5)
                    with self._lock:
                        if my_gen != self._gen or self._proc is not p:
                            break
                        stalled = (
                            self._subscribers > 0
                            and self._frame_ts > 0
                            and (time.time() - self._frame_ts) > 8.0
                        )
                        idle = (
                            self._subscribers == 0
                            and (time.time() - self._last_client_ts) > self.cfg.idle_stop_sec
                        )
                    if stalled or idle:
                        self._terminate_proc(p)
                        break
            threading.Thread(
                target=_watchdog,
                args=(local_proc, gen),
                name=f"obsbot-stream-watchdog-{self.camera_id}",
                daemon=True,
            ).start()

            buf = bytearray()
            win_start = time.time()
            win_frames = 0
            assert local_proc.stdout is not None

            while not self._stop_event.is_set():
                if self._subscribers == 0 and (time.time() - self._last_client_ts) > self.cfg.idle_stop_sec:
                    break
                chunk = local_proc.stdout.read(65536)
                if not chunk:
                    if not self._stop_event.is_set():
                        err = " | ".join(stderr_tail[-3:])
                        rc = local_proc.poll()
                        if not err and not got_any_frame:
                            err = "No video frames received (check macOS Camera permission or camera connection)"
                        with self._lock:
                            self._last_error = err or f"capture exited with code {rc}"
                        if (
                            used_native_helper
                            and not got_any_frame
                            and "permission denied" not in err.lower()
                            and "camera disconnected" not in err.lower()
                        ):
                            self._force_ffmpeg_fallback = True
                        self._force_device_rescan = True
                    break
                buf.extend(chunk)
                while True:
                    s = buf.find(SOI)
                    if s < 0:
                        # A header or the first SOI byte can straddle reads.
                        if len(buf) > HEADER_LIMIT:
                            del buf[:-HEADER_LIMIT]
                        break
                    e = buf.find(EOI, s + 2)
                    if e < 0:
                        if s > HEADER_LIMIT:
                            del buf[:s - HEADER_LIMIT]
                        break
                    pts = _frame_time(buf[:s]) if used_native_helper else None
                    frame = bytes(buf[s : e + 2])
                    del buf[: e + 2]
                    got_any_frame = True
                    now = time.time()
                    win_frames += 1
                    dt = now - win_start
                    with self._cond:
                        if gen != self._gen:
                            return
                        self._frame = frame
                        self._frame_seq += 1
                        self._frame_ts = now
                        self._last_error = None
                        self._backoff_sec = 0.8
                        if used_native_helper:
                            self._force_ffmpeg_fallback = False
                        if dt >= 1.0:
                            self._fps_est = win_frames / dt
                            win_start = now
                            win_frames = 0
                        sinks = list(self._frame_sinks)
                        self._cond.notify_all()
                    for sink in sinks:
                        try:
                            sink(frame, pts)
                        except Exception:
                            pass
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            self._terminate_proc(local_proc)
            with self._lock:
                is_current = (gen == self._gen)
                if is_current:
                    self._proc = None
                    self._running = False
                should_restart = is_current and (not self._stop_event.is_set()) and self._subscribers > 0
                if is_current:
                    self._restarting = should_restart
                delay = self._backoff_sec
                if should_restart:
                    self._backoff_sec = min(5.0, self._backoff_sec * 1.6)
                self._cond.notify_all()
            if should_restart:
                # Slow down retry loop when blocked by macOS Camera TCC permission denial
                with self._lock:
                    perm_err = bool(self._last_error and "permission denied" in self._last_error.lower())
                # Interruptible wait so hot-plug reconcile/restart wakes immediately (<1ms) instead of blocking t.join()
                if self._stop_event.wait(timeout=6.0 if perm_err else delay):
                    return
                with self._lock:
                    if gen != self._gen:
                        return
                    self._restarting = False
                if not self._stop_event.is_set():
                    self.start()
