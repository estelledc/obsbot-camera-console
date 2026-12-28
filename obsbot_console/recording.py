"""Pace the shared preview JPEG stream on a common monotonic video timeline."""

from __future__ import annotations

import threading
import time
from collections import deque
from itertools import islice
from typing import BinaryIO


class RecordingClock:
    """Batch callers arm all sinks before publishing one start instant."""

    def __init__(self) -> None:
        self.start: float | None = None
        self.deadline: float | None = None

    def begin(self, duration: float | None = None) -> None:
        start = time.monotonic()
        self.deadline = start + duration if duration is not None else None
        self.start = start

    def elapsed(self) -> float:
        return time.monotonic() - self.start if self.start is not None else 0.0


class RecordingFeed:
    """Nonblocking camera sink with one writer. Only the writer touches the pipe."""

    def __init__(self, clock: RecordingClock, fps: int, capacity: int = 45, *, cold: bool = False):
        self.clock = clock
        self.fps = fps
        self.ready = threading.Event()
        self._cold = cold
        self._first = self._previous = None
        self._steady_frames = 0
        self._cond = threading.Condition()
        self._queue: deque[tuple[float, bytes]] = deque(maxlen=capacity)
        self._end: float | None = None
        self._first_pts = self._last_pts = None
        self._cutoff = None
        self._past_cutoff = False
        self.source_timestamps = 0
        self.received = self.queue_drops = self.submitted = 0
        self.repeated = self.trimmed = 0
        self.error: str | None = None

    def __call__(self, frame: bytes, pts: float | None = None) -> None:
        # Prefer AVFoundation capture time. Fall back to callback time before
        # encoder backpressure can affect the interval.
        now = time.monotonic() if pts is None else pts
        start = self.clock.start
        if start is None or now < start:
            if not self.ready.is_set():
                self._warm_up(now)
            return
        with self._cond:
            if self._end is not None:
                return
            cutoff = self._cutoff if self._cutoff is not None else self.clock.deadline
            if cutoff is not None and now >= cutoff:
                self._past_cutoff = True
                self._cond.notify_all()
                return
            if pts is not None:
                self.source_timestamps += 1
            if self._first_pts is None:
                self._first_pts = now
            self._last_pts = now
            self.received += 1
            if len(self._queue) == self._queue.maxlen:
                self.queue_drops += 1
            self._queue.append((now, frame))
            self._cond.notify_all()

    def _warm_up(self, now: float) -> None:
        # Newly opened AVFoundation sessions can change formats and pause
        # several times after the first JPEG. Keep already-live starts fast.
        if self._first is None:
            self._first = now
        if self._previous is not None and (now - self._previous) * self.fps > 2.5:
            self._steady_frames = 0
        self._steady_frames += 1
        self._previous = now
        if not self._cold or self._steady_frames >= self.fps * .75 or now - self._first >= 3:
            self.ready.set()

    def finish(self, end: float) -> None:
        # A separate end marker cannot evict a frame from a full queue.
        with self._cond:
            self._cutoff = end
            # JPEG compression can still be in flight for a pre-stop exposure.
            if self.source_timestamps and self._last_pts < end:
                self._cond.wait_for(lambda: self._past_cutoff, timeout=.12)
            self._end = end
            self._cond.notify_all()

    def stats(self) -> dict[str, int | float | None]:
        start = self.clock.start
        return {
            "received": self.received,
            "source_timestamps": self.source_timestamps,
            "first_ms": round((self._first_pts - start) * 1000, 3) if self._first_pts is not None else None,
            "last_ms": round((self._last_pts - start) * 1000, 3) if self._last_pts is not None else None,
            "queue_drops": self.queue_drops,
            "submitted": self.submitted,
            "repeated": self.repeated,
            "trimmed": self.trimmed,
        }

    def _submit(self, pipe: BinaryIO, frame: bytes, count: int) -> None:
        if count > 2 * self.fps + 1:
            raise RuntimeError("Video stalled for over two seconds, refusing prolonged freeze")
        for i in range(count):
            pipe.write(frame)
            self.submitted += 1
            if i:
                self.repeated += 1

    def _slot(self, timestamp: float, start: float) -> int:
        # Anchor to the first sample's phase. An exposure near the edge of
        # a time slot must not hop between adjacent slots due to small jitter.
        first = self._first_pts
        return int((first - start) * self.fps) + round((timestamp - first) * self.fps)

    def _confirmed_gap(self, start: float, expected: int, missing: int) -> int:
        # The helper can deliver several buffered JPEGs together after a stall.
        # Look ahead only on a suspected gap, never on the preview thread.
        window = min(self._queue.maxlen, max(3, round(self.fps * .12)))
        with self._cond:
            self._cond.wait_for(lambda: len(self._queue) >= window or self._end is not None)
            for i, (timestamp, _) in enumerate(islice(self._queue, window), 1):
                if self._end is not None and timestamp >= self._end:
                    break
                lag = self._slot(timestamp, start) - expected - i
                missing = min(missing, lag)
        return max(0, missing)

    def write_to(self, pipe: BinaryIO) -> None:
        pending = None
        copies = 0
        while True:
            with self._cond:
                self._cond.wait_for(lambda: self._queue or self._end is not None)
                if not self._queue:
                    break
                timestamp, frame = self._queue.popleft()
                if self._end is not None and timestamp >= self._end:
                    self.trimmed += 1
                    continue

            start = self.clock.start
            assert start is not None
            slot = self._slot(timestamp, start)
            # Keep one pending frame. A callback close to a slot boundary
            # can land on either side even when the source cadence is perfect.
            expected = self.submitted + copies
            if slot < expected - 1:
                self.trimmed += 1
                continue
            missing = 0
            if slot > expected:
                missing = self._confirmed_gap(start, expected, slot - expected)
                if missing > 2 * self.fps:
                    raise RuntimeError("Video stalled for over two seconds")
            if pending is not None:
                # Bound the temporal error during a real gap. Use the nearest
                # exposure on either side, with ties going to the older frame.
                older = (missing + 1) // 2
                self._submit(pipe, pending, copies + older)
                missing -= older
            copies = 1 + missing
            pending = frame

        if pending is None or self.clock.start is None:
            raise RuntimeError("No video frames received during recording")
        target = max(1, round((self._end - self.clock.start) * self.fps))
        if target <= self.submitted:
            self.trimmed += 1
        else:
            self._submit(pipe, pending, target - self.submitted)

    def run(self, pipe: BinaryIO) -> None:
        try:
            with pipe:
                self.write_to(pipe)
        except (OSError, ValueError, RuntimeError) as exc:
            self.error = self.error or str(exc)
