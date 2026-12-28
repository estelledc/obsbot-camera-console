"""Deterministic timing and backpressure tests without camera hardware."""

from __future__ import annotations

import io
import unittest
from unittest.mock import patch

from obsbot_console.recording import RecordingClock, RecordingFeed


class RecordingTests(unittest.TestCase):
    def setUp(self):
        monotonic = patch("obsbot_console.recording.time.monotonic")
        self.now = monotonic.start()
        self.addCleanup(monotonic.stop)
        self.clock = RecordingClock()

    def begin(self):
        self.now.return_value = 100
        self.clock.begin()

    def push(self, feed, slot, frame):
        self.now.return_value = 100 + slot / feed.fps
        feed(frame)

    def encode(self, feed, seconds):
        feed.finish(100 + seconds)
        video = io.BytesIO()
        feed.write_to(video)
        return video.getvalue()

    def test_staggered_start_common_stop(self):
        a, b = RecordingFeed(self.clock, 60), RecordingFeed(self.clock, 30)
        self.push(a, -300, b"warm")
        self.push(b, -1, b"warm")
        self.assertTrue(a.ready.is_set() and b.ready.is_set())
        self.begin()
        for feed in (a, b):
            for i in range(feed.fps // 2):
                self.push(feed, i + .4, b"x")
            self.push(feed, feed.fps // 2 + .1, b"late")
            self.assertEqual(self.encode(feed, .5), b"x" * (feed.fps // 2))
            self.assertEqual(feed.trimmed, 1)
            self.assertEqual(feed.repeated, 0)

    def test_jitter_and_full_queue_at_stop(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60, capacity=300)
        for i in range(300):
            jitter = .96 * ((i * 13) % 23) / 22 if i < 120 else 0
            self.push(feed, i + jitter, bytes([i % 256]))
        self.assertEqual(self.encode(feed, 5), bytes(i % 256 for i in range(300)))
        self.assertEqual((feed.received, feed.submitted, feed.queue_drops, feed.repeated, feed.trimmed), (300, 300, 0, 0, 0))

    def test_gap_holds_previous_image_then_recovers(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60)
        for i, byte in zip([0, 2, 3, 7, 8], b"abcde"):
            self.push(feed, i + .3, bytes([byte]))
        self.assertEqual(self.encode(feed, 10 / 60), b"aabccccdee")
        self.assertEqual(feed.repeated, 5)
        self.assertEqual(feed.queue_drops, 0)

    def test_transient_delay_does_not_lose_frames(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60)
        for slot, frame in zip([.2, 2.1, 2.2, 3.2], b"abcd"):
            self.push(feed, slot, bytes([frame]))
        self.assertEqual(self.encode(feed, 4 / 60), b"abcd")
        self.assertEqual(feed.trimmed, 0)

    def test_late_burst_keeps_all_source_frames(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60)
        for slot, frame in zip([.2, 4.1, 4.2, 4.3, 4.4, 5.2, 6.2], b"abcdefg"):
            self.push(feed, slot, bytes([frame]))
        self.assertEqual(self.encode(feed, 7 / 60), b"abcdefg")
        self.assertEqual(feed.repeated, 0)
        self.assertEqual(feed.trimmed, 0)

    def test_cold_start_ignores_format_switch_pauses(self):
        feed = RecordingFeed(self.clock, 60, cold=True)
        for i in [0, 14, 30, *range(60, 104)]:
            self.push(feed, i, b"warm")
        self.assertFalse(feed.ready.is_set())
        self.push(feed, 104, b"warm")
        self.assertTrue(feed.ready.is_set())
        self.assertEqual(feed.received, 0)

    def test_native_time_prefix_and_fallback(self):
        from obsbot_console.worker import _frame_time

        self.now.return_value = 100
        self.assertEqual(_frame_time(bytearray(b"PTS 99.984\n")), 99.984)
        for invalid in (b"", b"PTS invalid\n", b"PTS 99.", b"PTS nan\n", b"PTS 6.0\n"):
            self.assertIsNone(_frame_time(invalid))

    def test_capture_times_survive_delivery_jitter_and_stop(self):
        from threading import Thread

        self.begin()
        feed = RecordingFeed(self.clock, 60)
        self.now.return_value = 100.2
        feed(b"old", 99.999)
        feed(b"a", 100.001)
        feed(b"b", 100.018)
        # Stop can race delivery of an exposure from before the cutoff.
        stopper = Thread(target=feed.finish, args=(100.05,))
        stopper.start()
        feed(b"c", 100.034)
        feed(b"late", 100.051)
        stopper.join(timeout=1)
        self.assertFalse(stopper.is_alive())
        pipe = io.BytesIO()
        feed.write_to(pipe)
        self.assertEqual(pipe.getvalue(), b"abc")
        self.assertEqual(feed.stats()["first_ms"], 1)
        self.assertEqual(feed.repeated, 0)

    def test_overload_is_visible_and_does_not_shorten_video(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60, capacity=2)
        for i in range(5):
            self.push(feed, i + .2, bytes([i]))
        self.assertEqual(self.encode(feed, 5 / 60), bytes([3, 3, 3, 3, 4]))
        self.assertEqual(feed.queue_drops, 3)
        self.assertEqual(feed.repeated, 3)

    def test_long_stall_is_reported(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60)
        self.push(feed, .2, b"x")
        feed.finish(110)
        feed.run(io.BytesIO())
        self.assertIn("stalled", feed.error)
        self.assertEqual(feed.submitted, 0)

    @patch("obsbot_console.media.ensure_macos_capture_helper", return_value="helper")
    @patch("obsbot_console.media.subprocess.Popen")
    def test_shared_recorder_uses_selected_fps_and_waits_for_batch(self, popen, _helper):
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from obsbot_console.config import ConsoleConfig
        from obsbot_console.media import MediaManager

        worker = Mock()
        worker.status.return_value = {"running": True, "fps_actual": 120}
        worker.subscribe.side_effect = lambda: worker.add_frame_sink.call_args.args[0](b"warm")
        proc = popen.return_value
        proc.poll.return_value = None
        proc.returncode = 0
        proc.stdin = io.BytesIO()
        proc.stderr = proc.stdout = None
        with TemporaryDirectory() as folder:
            cfg = ConsoleConfig(quality="720p120", ffmpeg_bin="ffmpeg", recordings_dir=folder)
            devices = {"backend": "avfoundation", "audio": [], "video": [
                {"index": 0, "name": cfg.video_device_name, "unique_id": "test"}
            ]}
            manager = MediaManager(cfg, worker)
            manager.start_recording(with_audio=False, av_devices=devices, clock=self.clock)
            cmd = popen.call_args.args[0]
            self.assertNotIn("-use_wallclock_as_timestamps", cmd)
            self.assertEqual(cmd[cmd.index("-framerate") + 1], "120")
            self.assertLess(cmd.index("-framerate"), cmd.index("-i"))
            self.assertEqual(cmd[cmd.index("-fps_mode") + 1], "passthrough")
            self.assertIsNone(self.clock.start)
            self.begin()
            feed = worker.add_frame_sink.call_args.args[0]
            for i in range(12):
                self.push(feed, i + .5, b"x")
            result = manager.stop_recording(100.1)
            self.assertIsNone(result["last_error"])
            self.assertEqual(result["frame_stats"]["submitted"], 12)
            worker.remove_frame_sink.assert_called_once_with(feed)
            worker.unsubscribe.assert_called_once()
            self.assertTrue(proc.stdin.closed)

            # FFmpeg opens the microphone after the first video packet. Leave
            # startup headroom and keep the audio reader running during encode.
            proc.stdin = io.BytesIO()
            devices["audio"] = [{"index": 0, "name": cfg.audio_device_name}]
            manager.start_recording(with_audio=True, av_devices=devices)
            cmd = popen.call_args.args[0]
            self.assertIn("zerolatency", cmd)
            self.assertLessEqual(float(cmd[cmd.index("-shortest_buf_duration") + 1]), .2)
            self.assertIn("+delay_moov", cmd[cmd.index("-movflags") + 1])
            feed = worker.add_frame_sink.call_args.args[0]
            self.assertGreaterEqual(feed._queue.maxlen, feed.fps * 2)
            start = feed.clock.start
            feed(b"x")
            self.assertIsNone(manager.stop_recording(start + 1 / feed.fps)["last_error"])
