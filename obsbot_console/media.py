"""Snapshot capture and local fragmented-MP4 recording manager (stdlib only)."""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import CameraSlotConfig, ConsoleConfig
from .platform_media import (
    build_ffmpeg_input_args,
    detect_capture_backend,
    ensure_macos_capture_helper,
    list_capture_devices,
    resolve_device,
)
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
        self._rec_cap_proc: subprocess.Popen[bytes] | None = None
        self._rec_sink: Callable[[bytes], None] | None = None
        self._rec_queue: queue.Queue[bytes | None] | None = None
        self._rec_feeder: threading.Thread | None = None
        self._rec_subscribed: bool = False
        self._rec_path: Path | None = None
        self._rec_start_ts: float = 0.0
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

    def _detach_rec_sink(self) -> tuple[queue.Queue[bytes | None] | None, threading.Thread | None]:
        with self._lock:
            rec_sink = self._rec_sink
            rec_queue = self._rec_queue
            rec_feeder = self._rec_feeder
            subscribed = self._rec_subscribed
            self._rec_sink = None
            self._rec_queue = None
            self._rec_feeder = None
            self._rec_subscribed = False
        if rec_sink is not None:
            self.worker.remove_frame_sink(rec_sink)
        if subscribed:
            self.worker.unsubscribe()
        if rec_queue is not None:
            try:
                rec_queue.put_nowait(None)
            except queue.Full:
                try:
                    rec_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    rec_queue.put_nowait(None)
                except queue.Full:
                    pass
        return rec_queue, rec_feeder

    def recording_status(self) -> dict[str, Any]:
        stale_feeder: threading.Thread | None = None
        with self._lock:
            active = self._rec_proc is not None and self._rec_proc.poll() is None
            if self._rec_proc is not None and not active:
                if self._rec_proc.returncode not in (0, 255, -2, -15) and self._rec_stderr_tail:
                    self._rec_error = " | ".join(self._rec_stderr_tail[-3:])[-400:]
                self._close_proc_pipes(self._rec_proc)
                self._rec_proc = None
                _, stale_feeder = self._detach_rec_sink()
            size = self._rec_path.stat().st_size if (self._rec_path and self._rec_path.exists()) else 0
            status = {
                "camera_id": self.camera_id,
                "recording": active,
                "filename": self._rec_path.name if active and self._rec_path else None,
                "duration_sec": round(time.time() - self._rec_start_ts, 1) if active else 0.0,
                "size_bytes": size if active else 0,
                "with_audio": self._rec_with_audio if active else None,
                "video_index": self._rec_video_idx if active else None,
                "audio_index": self._rec_audio_idx if active else None,
                "last_error": self._rec_error,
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
    ) -> dict[str, Any]:
        with self._lock:
            if self._rec_proc is not None and self._rec_proc.poll() is None:
                return self.recording_status()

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
            cap_proc: subprocess.Popen[bytes] | None = None
            rec_sink: Callable[[bytes], None] | None = None
            rec_queue: queue.Queue[bytes | None] | None = None
            rec_feeder: threading.Thread | None = None
            subscribed = False

            if helper:
                # Reuse the shared StreamMjpegWorker capture process instead of opening the camera twice
                cmd = [
                    ffmpeg_bin,
                    "-hide_banner",
                    "-loglevel", "warning",
                    "-use_wallclock_as_timestamps", "1",
                    "-f", "mjpeg",
                    "-i", "pipe:0",
                ]
                if adev is not None:
                    cmd += ["-f", "avfoundation", "-i", f":{adev['index']}", "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
                cmd += [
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
                rec_queue = queue.Queue(maxsize=45)

                def _on_frame(frame: bytes, q: queue.Queue[bytes | None] = rec_queue) -> None:
                    try:
                        q.put_nowait(frame)
                    except queue.Full:
                        # Drop oldest frame rather than stalling the live preview worker
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            q.put_nowait(frame)
                        except queue.Full:
                            pass

                def _feed_ffmpeg(p: subprocess.Popen[bytes], q: queue.Queue[bytes | None]) -> None:
                    try:
                        while True:
                            item = q.get()
                            if item is None:
                                break
                            if p.poll() is not None or not p.stdin:
                                break
                            p.stdin.write(item)
                    except (BrokenPipeError, OSError, ValueError):
                        pass
                    finally:
                        if p.stdin:
                            try:
                                p.stdin.flush()
                                p.stdin.close()
                            except Exception:
                                pass

                rec_sink = _on_frame
                self.worker.add_frame_sink(rec_sink)
                self.worker.subscribe()
                subscribed = True
                rec_feeder = threading.Thread(
                    target=_feed_ffmpeg,
                    args=(proc, rec_queue),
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
            self._rec_cap_proc = cap_proc
            self._rec_sink = rec_sink
            self._rec_queue = rec_queue
            self._rec_feeder = rec_feeder
            self._rec_subscribed = subscribed
            self._rec_proc = proc
            self._rec_path = out_path
            self._rec_start_ts = time.time()
            self._rec_with_audio = aidx is not None
            self._rec_video_idx = vidx
            self._rec_audio_idx = aidx

            # Drain ffmpeg stderr in background so long recordings never block on full pipe
            tail = self._rec_stderr_tail
            def _drain_rec_stderr(p: subprocess.Popen[bytes]) -> None:
                if not p.stderr:
                    return
                try:
                    for raw_line in p.stderr:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line:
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
        return self.recording_status()

    def stop_recording(self) -> dict[str, Any]:
        with self._lock:
            cap_proc = self._rec_cap_proc
            proc = self._rec_proc
            path = self._rec_path
            self._rec_cap_proc = None
            self._rec_proc = None
        rec_queue, rec_feeder = self._detach_rec_sink()
        if rec_feeder and rec_feeder.is_alive():
            rec_feeder.join(timeout=2.0)
        if cap_proc and cap_proc.poll() is None:
            try:
                cap_proc.terminate()
                cap_proc.wait(timeout=2.0)
            except Exception:
                try:
                    cap_proc.kill()
                    cap_proc.wait(timeout=1.0)
                except Exception:
                    pass
        if proc and proc.poll() is None:
            try:
                if proc.stdin and not cap_proc and rec_queue is None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                proc.wait(timeout=5.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
        if proc:
            self._close_proc_pipes(proc)
        if cap_proc:
            self._close_proc_pipes(cap_proc)
        size = path.stat().st_size if (path and path.exists()) else 0
        return {
            "camera_id": self.camera_id,
            "recording": False,
            "saved_filename": path.name if path and path.exists() else None,
            "path": str(path) if path and path.exists() else None,
            "size_bytes": size,
        }
