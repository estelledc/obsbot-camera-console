"""Shared single-ffmpeg AVFoundation -> MJPEG preview worker (stdlib only)."""

from __future__ import annotations

import re
import subprocess
import threading
import time
from typing import Any

from .config import ConsoleConfig

SOI = b"\xff\xd8"
EOI = b"\xff\xd9"


def list_avfoundation_devices(ffmpeg_bin: str) -> dict[str, list[dict[str, Any]]]:
    proc = subprocess.run(
        [ffmpeg_bin, "-f", "avfoundation", "-list_devices", "true", "-i", ""],
        capture_output=True,
        text=True,
        timeout=5,
    )
    video: list[dict[str, Any]] = []
    audio: list[dict[str, Any]] = []
    section = None
    for line in proc.stderr.splitlines():
        if "AVFoundation video devices:" in line:
            section = "video"
            continue
        if "AVFoundation audio devices:" in line:
            section = "audio"
            continue
        m = re.search(r"\[(\d+)\]\s+(.+)$", line)
        if m and section:
            item = {"index": int(m.group(1)), "name": m.group(2).strip()}
            (video if section == "video" else audio).append(item)
    return {"video": video, "audio": audio}


def resolve_device_index(devices: list[dict[str, Any]], preferred_name: str, fallback_substr: str = "OBSBOT") -> int | None:
    for d in devices:
        if d["name"] == preferred_name:
            return d["index"]
    for d in devices:
        if fallback_substr.lower() in d["name"].lower():
            return d["index"]
    return None


class StreamMjpegWorker:
    """Runs one shared ffmpeg capture process and fans out the latest JPEG frame."""

    def __init__(self, cfg: ConsoleConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._proc: subprocess.Popen[bytes] | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._subscribers = 0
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

    def status(self) -> dict[str, Any]:
        with self._lock:
            spec = self.cfg.quality_spec()
            return {
                "running": self._running,
                "restarting": self._restarting,
                "subscribers": self._subscribers,
                "quality": self.cfg.quality,
                "resolution": f"{spec['width']}x{spec['height']}",
                "target_fps": spec["fps"],
                "fps_actual": round(self._fps_est, 1),
                "frame_seq": self._frame_seq,
                "frame_age_sec": round(time.time() - self._frame_ts, 2) if self._frame_ts else None,
                "video_index": self._video_idx,
                "last_error": self._last_error,
            }

    def start(self) -> None:
        with self._lock:
            self._last_client_ts = time.time()
            if self._running:
                return
            self._stop_event.clear()
            self._last_error = None
            self._running = True
            self._thread = threading.Thread(target=self._run_loop, name="obsbot-mjpeg", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=3.0)
        with self._lock:
            self._running = False
            self._proc = None
            self._cond.notify_all()

    def restart(self) -> None:
        self.stop()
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

    def wait_next_frame(self, last_seq: int, timeout: float = 5.0) -> tuple[int, bytes]:
        with self._cond:
            self._last_client_ts = time.time()
            deadline = time.time() + timeout
            while self._frame_seq <= last_seq and self._running:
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

    def _build_cmd(self, video_idx: int) -> list[str]:
        spec = self.cfg.quality_spec()
        return [
            self.cfg.resolved_ffmpeg(),
            "-hide_banner",
            "-loglevel", "warning",
            "-f", "avfoundation",
            "-framerate", str(spec["fps"]),
            "-video_size", f"{spec['width']}x{spec['height']}",
            "-i", f"{video_idx}:none",
            "-fps_mode", "passthrough",
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "-q:v", str(self.cfg.mjpeg_quality),
            "pipe:1",
        ]

    def _run_loop(self) -> None:
        ffmpeg_bin = self.cfg.resolved_ffmpeg()
        try:
            devs = list_avfoundation_devices(ffmpeg_bin)
            vidx = resolve_device_index(devs["video"], self.cfg.video_device_name)
            if vidx is None:
                with self._lock:
                    self._last_error = f"Video device '{self.cfg.video_device_name}' not found via {ffmpeg_bin}"
                    self._running = False
                    self._cond.notify_all()
                return
            with self._lock:
                self._video_idx = vidx

            cmd = self._build_cmd(vidx)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            with self._lock:
                self._proc = proc
                self._frame_ts = time.time()

            # Drain stderr in background so ffmpeg can never deadlock on a full pipe buffer
            stderr_tail: list[str] = []
            def _drain_stderr() -> None:
                if not proc.stderr:
                    return
                for raw_line in proc.stderr:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line:
                        stderr_tail.append(line)
                        if len(stderr_tail) > 10:
                            stderr_tail.pop(0)
            threading.Thread(target=_drain_stderr, name="obsbot-ffmpeg-stderr", daemon=True).start()

            # Stall watchdog: terminate stalled ffmpeg if no new frame for 8s while subscribed
            def _watchdog() -> None:
                while not self._stop_event.is_set() and proc.poll() is None:
                    time.sleep(1.5)
                    with self._lock:
                        stalled = (
                            self._proc is proc
                            and self._subscribers > 0
                            and self._frame_ts > 0
                            and (time.time() - self._frame_ts) > 8.0
                        )
                        idle = (
                            self._proc is proc
                            and self._subscribers == 0
                            and (time.time() - self._last_client_ts) > self.cfg.idle_stop_sec
                        )
                    if stalled or idle:
                        try:
                            proc.terminate()
                            proc.wait(timeout=1.5)
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                        break
            threading.Thread(target=_watchdog, name="obsbot-stream-watchdog", daemon=True).start()

            buf = bytearray()
            win_start = time.time()
            win_frames = 0
            assert proc.stdout is not None

            while not self._stop_event.is_set():
                if self._subscribers == 0 and (time.time() - self._last_client_ts) > self.cfg.idle_stop_sec:
                    break
                chunk = proc.stdout.read(65536)
                if not chunk:
                    if not self._stop_event.is_set():
                        err = " | ".join(stderr_tail[-3:])
                        with self._lock:
                            self._last_error = err or f"ffmpeg exited with code {proc.poll()}"
                    break
                buf.extend(chunk)
                while True:
                    s = buf.find(SOI)
                    if s < 0:
                        if len(buf) > 2:
                            del buf[:-2]
                        break
                    e = buf.find(EOI, s + 2)
                    if e < 0:
                        if s > 0:
                            del buf[:s]
                        break
                    frame = bytes(buf[s : e + 2])
                    del buf[: e + 2]
                    now = time.time()
                    win_frames += 1
                    dt = now - win_start
                    with self._cond:
                        self._frame = frame
                        self._frame_seq += 1
                        self._frame_ts = now
                        self._backoff_sec = 0.8
                        if dt >= 1.0:
                            self._fps_est = win_frames / dt
                            win_start = now
                            win_frames = 0
                        self._cond.notify_all()
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
        finally:
            with self._lock:
                proc = self._proc
                self._proc = None
                self._running = False
                should_restart = (not self._stop_event.is_set()) and self._subscribers > 0
                self._restarting = should_restart
                delay = self._backoff_sec
                if should_restart:
                    self._backoff_sec = min(5.0, self._backoff_sec * 1.6)
                self._cond.notify_all()
            if proc:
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
            if should_restart:
                time.sleep(delay)
                with self._lock:
                    self._restarting = False
                if not self._stop_event.is_set():
                    self.start()
