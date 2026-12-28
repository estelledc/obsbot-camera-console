"""Timestamped macOS microphone input on the shared video recording clock."""

from __future__ import annotations

import math
import os
import subprocess
import threading
import time
from typing import BinaryIO

from .recording import RecordingClock

SAMPLE_RATE = 48000
STRIDE = 4  # stereo signed 16-bit PCM


class AudioTimeline:
    """Place native PCM blocks on a continuous sample grid, including gaps."""

    def __init__(self):
        self.samples = 0
        self.silence = 0
        self.trimmed = 0
        self.largest_gap = 0
        self.first_ms: float | None = None
        self.max_error_ms = 0.0

    def pad_to(self, pipe: BinaryIO, target: int) -> None:
        gap = target - self.samples
        if gap <= 0:
            return
        if gap > SAMPLE_RATE * 2:
            raise RuntimeError("Microphone stalled for over two seconds")
        pipe.write(bytes(gap * STRIDE))
        self.samples += gap
        self.silence += gap
        self.largest_gap = max(gap, self.largest_gap)

    def append(self, pipe: BinaryIO, pts: float, data: bytes, limit: int | None = None) -> None:
        offset = round(pts * SAMPLE_RATE)
        length = len(data) // STRIDE
        if offset + length <= 0:
            return  # warm-up block
        # Ignore sub-sample clock conversions, but never accumulate drift.
        delta = offset - self.samples
        if abs(delta) > 2:
            self.pad_to(pipe, min(offset, limit) if limit is not None else offset)
        skip = min(length, -delta) if delta < -2 else 0
        self.trimmed += skip
        count = length - skip
        if limit is not None:
            count = min(count, limit - self.samples)
        if count <= 0:
            return
        source_ms = 1000 * (pts + skip / SAMPLE_RATE)
        if self.first_ms is None:
            self.first_ms = source_ms
        error = source_ms - self.samples * 1000 / SAMPLE_RATE
        self.max_error_ms = max(self.max_error_ms, abs(error))
        pipe.write(data[skip * STRIDE:(skip + count) * STRIDE])
        self.samples += count

    def stats(self) -> dict:
        return {
            "sample_rate": SAMPLE_RATE,
            "samples": self.samples,
            "silence_samples": self.silence,
            "trimmed_samples": self.trimmed,
            "largest_gap_ms": round(self.largest_gap * 1000 / SAMPLE_RATE, 3),
            "first_ms": round(self.first_ms, 3) if self.first_ms is not None else None,
            "max_placement_error_ms": round(self.max_error_ms, 3),
        }


class Microphone:
    """Feed FFmpeg finite PCM through a second pipe, independently of JPEG writes."""

    def __init__(self, helper: str, device: dict, clock: RecordingClock, fps: int):
        self.clock = clock
        self.fps = fps
        self.timeline = AudioTimeline()
        self.ready = threading.Event()
        self.end: float | None = None
        self.error: str | None = None
        self.proc = subprocess.Popen(
            [helper, "--microphone", str(device["index"]), device["name"]],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.reader, writer = os.pipe()
        self.thread = threading.Thread(target=self._run, args=(writer,), daemon=True)
        self.thread.start()

    def _run(self, writer: int) -> None:
        try:
            with os.fdopen(writer, "wb") as pipe, self.proc.stdout as source:
                while True:
                    header = source.readline(80)
                    if not header:
                        raise RuntimeError("Microphone disconnected or access denied")
                    timestamp, size = header.split()
                    pts, n = float(timestamp), int(size)
                    if not math.isfinite(pts) or abs(time.monotonic() - pts) > 2:
                        raise RuntimeError("Invalid microphone clock")
                    if n <= 0 or n > SAMPLE_RATE * STRIDE or n % STRIDE:
                        raise RuntimeError("Invalid PCM block size")
                    data = source.read(n)
                    if len(data) != n:
                        raise RuntimeError("Truncated microphone block")
                    self.ready.set()
                    start = self.clock.start
                    end = self.end if self.end is not None else self.clock.deadline
                    if start is None:
                        if end is not None:
                            break
                        continue
                    limit = None
                    if end is not None:
                        frames = max(1, round((end - start) * self.fps))
                        limit = round(frames * SAMPLE_RATE / self.fps)
                    self.timeline.append(pipe, pts - start, data, limit)
                    if limit is not None and self.timeline.samples >= limit:
                        break
        except (ValueError, OSError, RuntimeError) as exc:
            self.error = str(exc)
        finally:
            self.ready.set()
            self.proc.terminate()

    def close(self) -> None:
        if self.reader is not None:
            os.close(self.reader)
            self.reader = None
        self.thread.join(timeout=.4)
        self.proc.terminate()
        try:
            self.proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.thread.join(timeout=.5)
