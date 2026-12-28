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

    def test_gap_selects_nearest_exposure_then_recovers(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60)
        for i, byte in zip([0, 2, 3, 7, 8], b"abcde"):
            self.push(feed, i + .3, bytes([byte]))
        self.assertEqual(self.encode(feed, 10 / 60), b"aabcccddee")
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

            # The mic is a second finite input, armed before the start instant.
            proc.stdin = io.BytesIO()
            devices["audio"] = [{"index": 0, "name": cfg.audio_device_name}]
            with patch("obsbot_console.media.Microphone") as microphone, patch("obsbot_console.media.os.close"):
                microphone.return_value.reader = 55
                microphone.return_value.error = None
                manager.start_recording(with_audio=True, av_devices=devices)
            cmd = popen.call_args.args[0]
            self.assertIn("zerolatency", cmd)
            self.assertNotIn("-shortest", cmd)
            self.assertNotIn("avfoundation", cmd)
            self.assertIn("pipe:55", cmd)
            self.assertEqual(popen.call_args.kwargs["pass_fds"], (55,))
            self.assertIn("+delay_moov", cmd[cmd.index("-movflags") + 1])
            feed = worker.add_frame_sink.call_args.args[0]
            self.assertGreaterEqual(feed._queue.maxlen, feed.fps * 2)
            start = feed.clock.start
            feed(b"x")
            self.assertIsNone(manager.stop_recording(start + 1 / feed.fps)["last_error"])

    def test_timed_session_uses_planned_cutoff_even_when_stop_thread_is_late(self):
        self.now.return_value = 100
        self.clock.begin(.05)
        feed = RecordingFeed(self.clock, 60)
        for i in range(5):
            self.push(feed, i + .1, bytes([i]))
        self.assertEqual(feed.received, 3)
        self.assertEqual(self.clock.deadline, 100.05)
        self.assertEqual(self.encode(feed, .05), bytes(range(3)))

    def test_real_gap_uses_closest_input_on_each_side(self):
        self.begin()
        feed = RecordingFeed(self.clock, 60)
        self.push(feed, .1, b"a")
        self.push(feed, 5.1, b"b")
        self.assertEqual(self.encode(feed, .1), b"aaabbb")
        self.assertEqual(feed.repeated, 4)
        self.assertEqual(feed.queue_drops, 0)


class MicrophoneTests(unittest.TestCase):
    def setUp(self):
        from obsbot_console.microphone import AudioTimeline
        self.timeline = AudioTimeline()
        self.pipe = io.BytesIO()

    def push(self, start, length, limit=None):
        self.timeline.append(self.pipe, start / 48000, b"abcd" * length, limit)

    def test_216ms_gap_preserves_next_block_position(self):
        self.push(0, 768)
        self.push(768 + 10404, 768)
        self.assertEqual(self.pipe.getvalue(), b"abcd" * 768 + bytes(4 * 10404) + b"abcd" * 768)
        self.assertEqual(self.timeline.stats()["largest_gap_ms"], 216.75)
        self.assertEqual(self.timeline.samples, 11940)

    def test_delayed_start_does_not_move_audio_to_zero(self):
        self.push(43200, 768)
        self.assertEqual(self.timeline.first_ms, 900)
        self.assertEqual(self.pipe.getvalue(), bytes(43200 * 4) + b"abcd" * 768)

    def test_warmup_overlap_and_shared_stop(self):
        self.push(-900, 768)
        self.push(-100, 768)
        self.push(650, 768, 800)
        self.push(1600, 768, 800)
        self.assertEqual(self.timeline.trimmed, 118)
        self.assertEqual(self.timeline.silence, 0)
        self.assertEqual(self.pipe.getvalue(), b"abcd" * 800)
        self.assertEqual(self.timeline.first_ms, 0)

    def test_clock_drift_is_corrected_at_sample_precision(self):
        class Sink:
            def write(self, block):
                return len(block)
        self.pipe = Sink()
        for i in range(112500):  # 30 minutes of 16 ms blocks on a clock 20 ppm slow
            self.push(i * 768 * 1.00002, 768, 86400000)
        self.assertEqual(self.timeline.samples, 86400000)
        self.assertLess(self.timeline.max_error_ms, .053)
        self.assertGreater(self.timeline.silence, 1700)

    def test_unbounded_silence_reports_failure(self):
        with self.assertRaisesRegex(RuntimeError, "stalled"):
            self.push(96001, 768)
        self.assertEqual(self.pipe.getvalue(), b"")


class TimedRecordingTests(unittest.TestCase):
    @patch("obsbot_console.cli.http.client.HTTPConnection")
    @patch("obsbot_console.cli.sys.platform", "darwin")
    def test_local_console_owns_recording_and_cannot_be_retried(self, connection):
        import json
        from types import SimpleNamespace
        from obsbot_console.cli import _console_recording
        from obsbot_console.config import ConsoleConfig

        args = SimpleNamespace(all=False, cam="2", duration=1800, no_audio=False, label="timed")
        client = connection.return_value
        status = json.dumps({
            "boot_id": "abc", "timed_recording": True,
            "cameras": [{"slot": {"id": "cam1"}}, {"slot": {"id": "cam2"}}],
        })
        client.getresponse.return_value.read.side_effect = [status, '{"ok":true}', status, OSError("lost")]
        self.assertTrue(_console_recording(ConsoleConfig(), args)["ok"])
        method, path, body, _ = client.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/record/timed"))
        self.assertEqual(json.loads(body), {
            "boot_id": "abc", "cam": "cam2", "duration": 1800,
            "all": False, "with_audio": True, "label": "timed",
        })
        with self.assertRaisesRegex(RuntimeError, "lost"):
            _console_recording(ConsoleConfig(), args)
        self.assertEqual(client.request.call_count, 4)

    def test_cancellation_stops_only_our_session(self):
        from unittest.mock import Mock
        from obsbot_console.media import record_for

        busy, idle = Mock(camera_id="cam1"), Mock(camera_id="cam2")
        busy.start_recording.side_effect = RuntimeError("busy")
        idle.stop_recording.return_value = {"last_error": None}
        result = record_for([busy, idle], 1800, True, "test", {}, cancelled=lambda: True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["errors"]["cam1"], "busy")
        self.assertIn("session", result["errors"])
        busy.stop_recording.assert_not_called()
        self.assertTrue(idle.start_recording.call_args.kwargs["exclusive"])
        self.assertIs(idle.stop_recording.call_args.kwargs["owner"], idle.start_recording.call_args.args[3])

    def test_stale_stop_does_not_touch_replacement(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from obsbot_console.config import ConsoleConfig
        from obsbot_console.media import MediaManager

        with TemporaryDirectory() as folder:
            manager = MediaManager(ConsoleConfig(recordings_dir=folder, captures_dir=folder), Mock())
            manager._owner = RecordingClock()
            proc = manager._rec_proc = Mock()
            self.assertTrue(manager.stop_recording(owner=RecordingClock())["last_error"])
            self.assertIs(manager._rec_proc, proc)
            self.assertFalse(proc.mock_calls)
