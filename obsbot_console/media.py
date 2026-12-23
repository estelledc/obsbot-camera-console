"""Snapshot capture and local fragmented-MP4 recording manager (stdlib only)."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ConsoleConfig
from .worker import StreamMjpegWorker, list_avfoundation_devices, resolve_device_index


class MediaManager:
    """Handles JPEG snapshots and local MP4 recording with optional microphone."""

    def __init__(self, cfg: ConsoleConfig, worker: StreamMjpegWorker):
        self.cfg = cfg
        self.worker = worker
        self.captures_dir = Path(cfg.captures_dir)
        self.recordings_dir = Path(cfg.recordings_dir)
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._rec_proc: subprocess.Popen[bytes] | None = None
        self._rec_path: Path | None = None
        self._rec_start_ts: float = 0.0
        self._rec_with_audio: bool = True
        self._rec_error: str | None = None
        self._rec_stderr_tail: list[str] = []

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
        name = f"{ts}_{safe}.jpg"
        path = self.captures_dir / name
        path.write_bytes(jpeg)
        return {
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

    def recording_status(self) -> dict[str, Any]:
        with self._lock:
            active = self._rec_proc is not None and self._rec_proc.poll() is None
            if self._rec_proc is not None and not active:
                if self._rec_proc.returncode not in (0, 255, -2, -15) and self._rec_stderr_tail:
                    self._rec_error = " | ".join(self._rec_stderr_tail[-3:])[-400:]
                self._close_proc_pipes(self._rec_proc)
                self._rec_proc = None
            size = self._rec_path.stat().st_size if (self._rec_path and self._rec_path.exists()) else 0
            return {
                "recording": active,
                "filename": self._rec_path.name if active and self._rec_path else None,
                "duration_sec": round(time.time() - self._rec_start_ts, 1) if active else 0.0,
                "size_bytes": size if active else 0,
                "with_audio": self._rec_with_audio if active else None,
                "last_error": self._rec_error,
            }

    @staticmethod
    def _close_proc_pipes(proc: subprocess.Popen[bytes]) -> None:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe:
                try:
                    pipe.close()
                except Exception:
                    pass

    def start_recording(self, with_audio: bool = True, label: str = "rec") -> dict[str, Any]:
        with self._lock:
            if self._rec_proc is not None and self._rec_proc.poll() is None:
                return self.recording_status()

            free_mb = shutil.disk_usage(self.recordings_dir).free // (1024 * 1024)
            if free_mb < 500:
                raise RuntimeError(f"Low disk space ({free_mb} MB free < 500 MB guard)")

            ffmpeg_bin = self.cfg.resolved_ffmpeg()
            devs = list_avfoundation_devices(ffmpeg_bin)
            vidx = resolve_device_index(devs["video"], self.cfg.video_device_name)
            if vidx is None:
                raise RuntimeError(f"Video device '{self.cfg.video_device_name}' not found")
            aidx = resolve_device_index(devs["audio"], self.cfg.audio_device_name) if with_audio else None

            spec = self.cfg.quality_spec()
            safe = "".join(c for c in label if c.isalnum() or c in "-_")[:24] or "rec"
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = self.recordings_dir / f"{ts}_{safe}.mp4"

            inp = f"{vidx}:{aidx}" if aidx is not None else f"{vidx}:none"
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "warning",
                "-f", "avfoundation",
                "-framerate", str(spec["fps"]),
                "-video_size", f"{spec['width']}x{spec['height']}",
                "-i", inp,
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-crf", "20",
                "-pix_fmt", "yuv420p",
            ]
            if aidx is not None:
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
            self._rec_proc = proc
            self._rec_path = out_path
            self._rec_start_ts = time.time()
            self._rec_with_audio = aidx is not None

            # Drain ffmpeg stderr in background so long recordings never block on full pipe
            tail = self._rec_stderr_tail
            def _drain_rec_stderr() -> None:
                if not proc.stderr:
                    return
                try:
                    for raw_line in proc.stderr:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if line:
                            tail.append(line)
                            if len(tail) > 10:
                                tail.pop(0)
                except Exception:
                    pass
            threading.Thread(target=_drain_rec_stderr, name="obsbot-rec-stderr", daemon=True).start()
        return self.recording_status()

    def stop_recording(self) -> dict[str, Any]:
        with self._lock:
            proc = self._rec_proc
            path = self._rec_path
            self._rec_proc = None
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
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
        size = path.stat().st_size if (path and path.exists()) else 0
        return {
            "recording": False,
            "saved_filename": path.name if path and path.exists() else None,
            "path": str(path) if path and path.exists() else None,
            "size_bytes": size,
        }
