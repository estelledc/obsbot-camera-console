"""Snapshot capture and local fragmented-MP4 recording manager (stdlib only)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import CameraSlotConfig, ConsoleConfig
from .microphone import Microphone, SAMPLE_RATE
from .platform_media import (
    build_ffmpeg_input_args,
    detect_capture_backend,
    ensure_macos_capture_helper,
    list_capture_devices,
    resolve_device,
)
from .recording import RecordingClock, RecordingFeed
from .worker import StreamMjpegWorker


class MediaManager:
    """Handles JPEG snapshots and local MP4 recording with optional microphone."""

    def __init__(
        self,
        cfg: ConsoleConfig,
        worker: StreamMjpegWorker,
        slot: CameraSlotConfig | None = None,
        occurrence: int = 0,
    ):
        self.cfg = cfg
        self.worker = worker
        self.slot = slot
        self._occurrence = occurrence
        self.captures_dir = Path(cfg.captures_dir)
        self.recordings_dir = Path(cfg.recordings_dir)
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._rec_proc: subprocess.Popen[bytes] | None = None
        self._mic: Microphone | None = None
        self._rec_feed: RecordingFeed | None = None
        self._rec_feeder: threading.Thread | None = None
        self._rec_path: Path | None = None
        self._rec_clock = RecordingClock()
        self._owner: RecordingClock | None = None
        self._rec_with_audio: bool = True
        self._rec_video_idx: int | None = None
        self._rec_audio_idx: int | None = None
        self._rec_error: str | None = None
        self._rec_stderr_tail: list[str] = []

    @property
    def camera_id(self) -> str:
        return self.slot.id if self.slot else "cam1"

    def capture_jpeg_bytes(self) -> bytes:
        # Fast path: grab latest frame from running preview stream
        frame = self.worker.get_latest_frame(max_age=2.0)
        if frame:
            return frame
        # Cold path: temporarily start worker and wait for a settled frame
        self.worker.subscribe()
        try:
            seq = 0
            frame_out = b""
            for _ in range(8):
                seq, frame_out = self.worker.wait_next_frame(seq, timeout=4.0)
                if not frame_out:
                    break
            if not frame_out:
                err = self.worker.status().get("last_error") or "Failed to capture frame from camera"
                raise RuntimeError(err)
            return frame_out
        finally:
            self.worker.unsubscribe()

    def save_snapshot(self, label: str = "snap") -> dict[str, Any]:
        jpeg = self.capture_jpeg_bytes()
        safe = "".join(c for c in label if c.isalnum() or c in "-_")[:24] or "snap"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        if self.slot and self.slot.id not in safe:
            name = f"{ts}_{self.slot.id}_{safe}.jpg"
        else:
            name = f"{ts}_{safe}.jpg"
        path = self.captures_dir / name
        path.write_bytes(jpeg)
        return {
            "camera_id": self.camera_id,
            "filename": name,
            "path": str(path),
            "size_bytes": len(jpeg),
            "created_at": datetime.now().isoformat(timespec="seconds"),
        }

    def list_files(self, folder: Path, suffix: str) -> list[dict[str, Any]]:
        if not folder.exists():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(folder.glob(f"*{suffix}"), key=lambda x: x.stat().st_mtime, reverse=True):
            st = p.stat()
            items.append({
                "filename": p.name,
                "size_bytes": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            })
        return items

    def delete_file(self, folder: Path, filename: str) -> bool:
        if "/" in filename or "\\" in filename or filename.startswith("."):
            raise ValueError("Invalid filename")
        target = folder / filename
        if not target.exists():
            return False
        target.unlink()
        return True

    def _detach_rec_sink(self, end: float) -> tuple[RecordingFeed | None, threading.Thread | None]:
        feed, feeder = self._rec_feed, self._rec_feeder
        self._rec_feed = self._rec_feeder = None
        if feed is not None:
            feed.finish(end)
            self.worker.remove_frame_sink(feed)
            self.worker.unsubscribe()
        return feed, feeder

    def recording_status(self) -> dict[str, Any]:
        stale_feeder: threading.Thread | None = None
        with self._lock:
            active = self._rec_proc is not None and self._rec_proc.poll() is None
            if self._rec_proc is not None and not active:
                self._rec_error = " | ".join(self._rec_stderr_tail[-3:])[-400:] or (
                    f"FFmpeg ended unexpectedly (status {self._rec_proc.returncode})"
                )
                self._close_proc_pipes(self._rec_proc)
                self._rec_proc = None
                stale_feed, stale_feeder = self._detach_rec_sink(time.monotonic())
                if stale_feed and stale_feed.error:
                    self._rec_error = stale_feed.error
                if self._mic:
                    self._mic.close()
                    self._mic = None
            size = self._rec_path.stat().st_size if (self._rec_path and self._rec_path.exists()) else 0
            status = {
                "camera_id": self.camera_id,
                "recording": active,
                "filename": self._rec_path.name if active and self._rec_path else None,
                "duration_sec": round(self._rec_clock.elapsed(), 1) if active else 0.0,
                "size_bytes": size if active else 0,
                "with_audio": self._rec_with_audio if active else None,
                "video_index": self._rec_video_idx if active else None,
                "audio_index": self._rec_audio_idx if active else None,
                "last_error": self._rec_error,
                "frame_stats": self._rec_feed.stats() if self._rec_feed else None,
                "audio_stats": self._mic.timeline.stats() if self._mic else None,
            }
        if stale_feeder and stale_feeder.is_alive():
            stale_feeder.join(timeout=1.0)
        return status

    @staticmethod
    def _close_proc_pipes(proc: subprocess.Popen[bytes]) -> None:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                try:
                    pipe.close()
                except Exception:
                    pass

    def start_recording(
        self,
        with_audio: bool = True,
        label: str = "rec",
        av_devices: dict[str, list[dict[str, Any]]] | None = None,
        clock: RecordingClock | None = None,
        exclusive: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self._rec_proc is not None and self._rec_proc.poll() is None:
                if exclusive:
                    raise RuntimeError("Camera is already recording")
                return self.recording_status()
            if self._rec_proc is not None:
                self.recording_status()  # detach a crashed encoder before rearming

            free_mb = shutil.disk_usage(self.recordings_dir).free // (1024 * 1024)
            if free_mb < 500:
                raise RuntimeError(f"Low disk space ({free_mb} MB free < 500 MB guard)")

            ffmpeg_bin = self.cfg.resolved_ffmpeg()
            devs = av_devices if av_devices is not None else list_capture_devices(ffmpeg_bin)
            backend = devs.get("backend") or detect_capture_backend()
            v_name = self.slot.video_device_name if self.slot else self.cfg.video_device_name
            a_name = self.slot.audio_device_name if self.slot else self.cfg.audio_device_name
            v_pref = self.slot.video_index if self.slot else None
            v_dev_id = (self.slot.video_device_id or None) if self.slot else None
            a_pref = self.slot.audio_index if self.slot else None
            if self.slot is not None and v_pref is None and not v_dev_id:
                raise RuntimeError(f"Camera '{self.camera_id}' is disconnected (cannot start recording)")
            vdev = resolve_device(
                devs["video"],
                v_name,
                preferred_index=v_pref,
                occurrence=self._occurrence,
                preferred_device_id=v_dev_id,
                strict_device_id=bool(self.slot is not None and v_dev_id),
            )
            if vdev is None:
                raise RuntimeError(f"Video device '{v_name}' not found ({backend})")
            if with_audio and a_pref != -1:
                adev = resolve_device(devs["audio"], a_name, preferred_index=a_pref, occurrence=self._occurrence)
            else:
                adev = None
            vidx = vdev["index"]
            aidx = adev["index"] if adev is not None else None

            spec = self.slot.quality_spec() if self.slot else self.cfg.quality_spec()
            safe = "".join(c for c in label if c.isalnum() or c in "-_")[:24] or "rec"
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            if self.slot and self.slot.id not in safe:
                out_path = self.recordings_dir / f"{ts}_{self.slot.id}_{safe}.mp4"
            else:
                out_path = self.recordings_dir / f"{ts}_{safe}.mp4"

            helper = ensure_macos_capture_helper() if (backend == "avfoundation" and vdev.get("unique_id")) else None
            batch = helper and clock is not None
            self._rec_clock = clock if batch else RecordingClock()
            self._owner = clock
            mic = None
            rec_feed = None
            rec_feeder = None

            if helper:
                # Reuse the shared StreamMjpegWorker capture process instead of opening the camera twice
                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel", "warning",
                    "-nostats", "-progress", "pipe:2",
                    "-f", "mjpeg", "-framerate", str(spec["fps"]), "-probesize", "32",
                    "-i", "pipe:0",
                ]
                movflags = "+frag_keyframe+empty_moov+default_base_moof"
                self._rec_error = None
                self._rec_stderr_tail = []
                stream = self.worker.status()
                cold = not stream["running"] or stream["fps_actual"] < .9 * spec["fps"]
                rec_feed = RecordingFeed(self._rec_clock, spec["fps"], 2 * spec["fps"], cold=cold)
                self.worker.add_frame_sink(rec_feed)
                try:
                    self.worker.subscribe()
                    fds = ()
                    if adev is not None:
                        mic = Microphone(helper, adev, self._rec_clock, spec["fps"])
                        fds = (mic.reader,)
                        # Both inputs end at the shared cutoff. No live -shortest
                        # queue can hold the other stream hostage on a PTS jump.
                        cmd += [
                            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "2",
                            "-probesize", "32", "-i", f"pipe:{mic.reader}",
                            "-map", "0:v:0", "-map", "1:a:0",
                            "-c:a", "aac", "-b:a", "128k", "-tune:v", "zerolatency",
                        ]
                        movflags += "+delay_moov"  # AAC priming via edit list
                    cmd += [
                        "-fps_mode", "passthrough", "-c:v", "libx264", "-bf", "0",
                        "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                        "-movflags", movflags, str(out_path),
                    ]
                    deadline = time.monotonic() + 9
                    if not rec_feed.ready.wait(timeout=9):
                        raise RuntimeError(self.worker.status().get("last_error") or "Camera did not deliver a frame")
                    if mic and (not mic.ready.wait(max(0, deadline - time.monotonic())) or mic.error):
                        raise RuntimeError(mic.error or "No microphone samples received")
                    proc = subprocess.Popen(
                        cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                        pass_fds=fds,
                    )
                    if mic:
                        os.close(mic.reader)
                        mic.reader = None
                except Exception:
                    if mic:
                        mic.close()
                    self.worker.remove_frame_sink(rec_feed)
                    self.worker.unsubscribe()
                    raise
                rec_feeder = threading.Thread(
                    target=rec_feed.run,
                    args=(proc.stdin,),
                    name=f"obsbot-rec-feed-{self.camera_id}",
                    daemon=True,
                )
                rec_feeder.start()
            else:
                input_args = build_ffmpeg_input_args(
                    backend=backend,
                    video_dev=vdev,
                    audio_dev=adev,
                    width=spec["width"],
                    height=spec["height"],
                    fps=spec["fps"],
                )
                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel", "warning",
                    *input_args,
                    "-c:v", "libx264",
                    "-preset", "veryfast",
                    "-crf", "20",
                    "-pix_fmt", "yuv420p",
                ]
                if adev is not None:
                    cmd += ["-c:a", "aac", "-b:a", "128k"]
                cmd += [
                    "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                    str(out_path),
                ]
                self._rec_error = None
                self._rec_stderr_tail = []
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            self._mic = mic
            self._rec_feed = rec_feed
            self._rec_feeder = rec_feeder
            self._rec_proc = proc
            self._rec_path = out_path
            if not batch:
                self._rec_clock.begin()
            self._rec_with_audio = aidx is not None
            self._rec_video_idx = vidx
            self._rec_audio_idx = aidx

            # Drain ffmpeg stderr in background so long recordings never block on full pipe
            tail = self._rec_stderr_tail
            progress = [0, time.monotonic()]
            def _drain_rec_stderr(p: subprocess.Popen[bytes]) -> None:
                if not p.stderr:
                    return
                try:
                    for raw_line in p.stderr:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line.startswith("out_time_us="):
                            value = line.partition("=")[2]
                            if value.isdigit() and int(value) > progress[0]:
                                progress[:] = [int(value), time.monotonic()]
                        elif line and "=" not in line.split(" ", 1)[0]:
                            tail.append(line)
                            if len(tail) > 10:
                                tail.pop(0)
                except Exception:
                    pass
            threading.Thread(
                target=_drain_rec_stderr,
                args=(proc,),
                name=f"obsbot-rec-stderr-{self.camera_id}",
                daemon=True,
            ).start()
            if rec_feed:
                def monitor() -> None:
                    while self._rec_proc is proc and proc.poll() is None:
                        time.sleep(.5)
                        start = rec_feed.clock.start
                        if start is None or self._rec_proc is not proc:
                            continue
                        error = rec_feed.error or (mic.error if mic else None)
                        if time.monotonic() - max(start, progress[1]) > 8:
                            error = error or "FFmpeg output stalled for 8 seconds"
                        if error:
                            rec_feed.error = error
                            proc.terminate()
                            try:
                                proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                            self.recording_status()
                            break
                threading.Thread(target=monitor, name=f"obsbot-rec-watch-{self.camera_id}", daemon=True).start()
        return self.recording_status()

    def stop_recording(
        self, stop_at: float | None = None, *, owner: RecordingClock | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if owner is not None and owner is not self._owner:
                return {"camera_id": self.camera_id, "last_error": "Recording stopped externally"}
            self._owner = None
            proc, path = self._rec_proc, self._rec_path
            self._rec_proc = None
            end = time.monotonic() if stop_at is None else stop_at
            mic, self._mic = self._mic, None
            if mic:
                mic.end = end
            feed, feeder = self._detach_rec_sink(end)
            error = self._rec_error
        if feeder:
            feeder.join(timeout=2.0)
        if mic:
            mic.close()
            error = error or mic.error
        if proc and proc.poll() is None:
            try:
                if proc.stdin and feed is None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                proc.wait(timeout=5.0)
            except (OSError, subprocess.TimeoutExpired) as exc:
                error = "FFmpeg did not finish writing the recording" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        if proc:
            self._close_proc_pipes(proc)
            if proc.returncode:
                error = error or f"FFmpeg exited with status {proc.returncode}"
        if feed and feed.error:
            error = error or feed.error
        size = path.stat().st_size if (path and path.exists()) else 0
        return {
            "camera_id": self.camera_id,
            "recording": False,
            "frame_stats": feed.stats() if feed else None,
            "audio_stats": mic.timeline.stats() if mic else None,
            "last_error": error,
            "saved_filename": path.name if path and path.exists() else None,
            "path": str(path) if path and path.exists() else None,
            "size_bytes": size,
        }


def record_for(
    managers: list[MediaManager], duration: float, with_audio: bool, label: str,
    devices: dict, cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    """Run a timed CLI recording in the process that owns the previews."""
    clock = RecordingClock()
    errors = {}
    results = {}
    started = []

    def start(m: MediaManager) -> None:
        m.start_recording(with_audio, label, devices, clock, exclusive=True)

    with ThreadPoolExecutor(max_workers=max(1, len(managers))) as pool:
        jobs = [(m, pool.submit(start, m)) for m in managers]
        try:
            for m, job in jobs:
                try:
                    job.result()
                    started.append(m)
                except Exception as exc:
                    errors[m.camera_id] = str(exc)
            clock.begin(duration)
            while started:
                remaining = duration - clock.elapsed()
                if remaining <= 0:
                    break
                if cancelled():
                    errors["session"] = "Recording cancelled"
                    break
                if not any(m._owner is clock and m.recording_status()["recording"] for m in started):
                    break
                time.sleep(min(.5, remaining))
        finally:
            stop_at = time.monotonic()
            if clock.deadline is not None:
                stop_at = min(stop_at, clock.deadline)
            stops = [(m, pool.submit(m.stop_recording, stop_at, owner=clock)) for m in started]
            for m, job in stops:
                try:
                    result = job.result()
                    results[m.camera_id] = result
                    if result.get("last_error"):
                        errors[m.camera_id] = result["last_error"]
                except Exception as exc:
                    errors[m.camera_id] = str(exc)
    return {"ok": bool(results) and not errors, "recordings": results, "errors": errors}
