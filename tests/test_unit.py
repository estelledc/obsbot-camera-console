"""Unit tests for obsbot-camera-console (no hardware required)."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from obsbot_console.config import CameraSlotConfig, ConsoleConfig, load_config, load_presets, save_config, save_presets
from obsbot_console.uvc import arcsec_to_deg, clamp, deg_to_arcsec
from obsbot_console.xu import crc16_usb, decode_response, encode_frame, encode_short

ROOT = Path(__file__).resolve().parent.parent


class TestUnit(unittest.TestCase):
    def test_xu_protocol_crc_and_framing(self) -> None:
        self.assertEqual(crc16_usb(b"123456789"), 0xB4C8)
        pkt = encode_frame(0x20, 0x25, 0x04, b"\xc4\x30", b"\x00")
        self.assertEqual(
            pkt[:17],
            bytes.fromhex("aa 25 20 00 0c 00 ab da 0a 04 c4 30 01 00 e6 3f 00"),
        )
        short = encode_short(0x16, b"\x02\x00")
        self.assertEqual(short[:4], bytes([0x16, 0x02, 0x02, 0x00]))
        rsp = bytes.fromhex("aa 29 01 00 0c 00 f0 45 0d 0a 08 04 08 00 77 aa 01 04 04 06 00 00 00 00") + bytes(36)
        dec = decode_response(rsp, 1, b"\x08\x04")
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual(dec[0], 0x29)
        self.assertEqual(dec[1][:4], b"\x01\x04\x04\x06")
    def test_angle_conversion(self) -> None:
        self.assertEqual(deg_to_arcsec(20.0), 72000)
        self.assertEqual(deg_to_arcsec(-84.0), -302400)
        self.assertEqual(arcsec_to_deg(72000), 20.0)
        self.assertEqual(clamp(200, -130, 130), 130)
        self.assertEqual(clamp(-200, -130, 130), -130)

    def test_config_defaults(self) -> None:
        cfg = ConsoleConfig()
        self.assertEqual(cfg.listen_host, "127.0.0.1")
        self.assertEqual(cfg.listen_port, 8766)
        for config in (cfg, CameraSlotConfig()):
            self.assertEqual(config.quality, "720p60")
            spec = config.quality_spec()
            self.assertEqual((spec["width"], spec["height"], spec["fps"]), (1280, 720, 60))
            config.quality = "unknown"
            self.assertEqual(config.quality_spec(), spec)

    def test_discovery_quality_defaults_and_overrides(self) -> None:
        from unittest import mock
        from obsbot_console import http_api
        from obsbot_console.worker import StreamMjpegWorker

        devices = {"video": [{"index": i, "name": "OBSBOT Tiny SE"} for i in range(2)]}
        cfg = ConsoleConfig(ffmpeg_bin="ffmpeg", libusb_path="libusb")
        with mock.patch.object(http_api, "list_capture_devices", return_value=devices), \
                mock.patch.object(http_api, "enumerate_obsbot_usb_devices", return_value=[]):
            slots = http_api.discover_camera_slots(cfg)
            self.assertEqual([s.quality for s in slots], ["720p60", "720p60"])
            for slot in slots:
                worker = StreamMjpegWorker(cfg, slot=slot)
                self.assertEqual(worker.status()["target_fps"], 60)

            cfg.cameras = [CameraSlotConfig(quality="720p30")]
            cfg.quality = "1080p30"
            slots = http_api.discover_camera_slots(cfg, force=True)
            self.assertEqual([s.quality for s in slots], ["720p30", "1080p30"])

    def test_presets_roundtrip(self) -> None:
        tmp = ROOT / "tests" / "_tmp_presets.json"
        try:
            data = {"p1": {"id": "p1", "name": "Center", "pan_deg": 0.0, "tilt_deg": 0.0, "zoom": 0}}
            save_presets(data, tmp)
            self.assertEqual(load_presets(tmp), data)
        finally:
            if tmp.exists():
                tmp.unlink()

    def test_cli_commands_discovery(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "obsbotctl.py"), "commands"],
            capture_output=True,
            text=True,
            check=True,
        )
        out = json.loads(proc.stdout)
        self.assertTrue(out["ok"])
        cmds = {c["cmd"] for c in out["commands"]}
        self.assertIn("ptz move", cmds)
        self.assertIn("snap", cmds)
        self.assertIn("rec", cmds)

    def test_media_lock_is_reentrant_and_worker_status_shape(self) -> None:
        from obsbot_console.media import MediaManager
        from obsbot_console.worker import StreamMjpegWorker

        cfg = ConsoleConfig()
        worker = StreamMjpegWorker(cfg)
        st = worker.status()
        self.assertIn("restarting", st)
        self.assertFalse(st["running"])

        media = MediaManager(cfg, worker)
        # Re-entering _lock must not deadlock (regression for start_recording -> recording_status)
        with media._lock:
            rst = media.recording_status()
            self.assertFalse(rst["recording"])

    def test_dual_camera_config_and_device_resolution(self) -> None:
        from obsbot_console.worker import StreamMjpegWorker, resolve_device_index

        devs = [
            {"index": 0, "name": "OBSBOT Tiny SE StreamCamera"},
            {"index": 1, "name": "OBSBOT Tiny SE StreamCamera"},
            {"index": 2, "name": "Capture screen 0"},
        ]
        self.assertEqual(resolve_device_index(devs, "OBSBOT Tiny SE StreamCamera", occurrence=0), 0)
        self.assertEqual(resolve_device_index(devs, "OBSBOT Tiny SE StreamCamera", occurrence=1), 1)
        self.assertEqual(resolve_device_index(devs, "OBSBOT Tiny SE StreamCamera", preferred_index=1, occurrence=0), 1)

        tmp_cfg = ROOT / "tests" / "_tmp_config.json"
        try:
            cfg = ConsoleConfig(
                view_mode="pip",
                cameras=[
                    CameraSlotConfig(
                        id="cam1",
                        label="Left",
                        video_index=0,
                        audio_index=1,
                        usb_bus=1,
                        usb_address=1,
                        quality="720p30",
                        home_ptz={"pan_deg": -25.0, "tilt_deg": 10.0, "zoom": 0, "zoom_factor": 1.2},
                    ),
                    CameraSlotConfig(id="cam2", label="Right", video_index=1, audio_index=2, usb_bus=3, usb_address=1, quality="1080p30"),
                ],
            )
            save_config(cfg, tmp_cfg)
            loaded = load_config(tmp_cfg)
            self.assertEqual(loaded.view_mode, "pip")
            self.assertEqual(len(loaded.cameras), 2)
            self.assertEqual(loaded.cameras[0].label, "Left")
            self.assertEqual(loaded.cameras[0].quality, "720p30")
            self.assertEqual(loaded.cameras[0].home_ptz, {"pan_deg": -25.0, "tilt_deg": 10.0, "zoom": 0, "zoom_factor": 1.2})
            self.assertIsNone(loaded.cameras[1].home_ptz)
            self.assertEqual(loaded.cameras[1].usb_bus, 3)
            self.assertEqual(loaded.cameras[1].quality, "1080p30")

            w2 = StreamMjpegWorker(loaded, slot=loaded.cameras[1], occurrence=1)
            st2 = w2.status()
            self.assertEqual(st2["camera_id"], "cam2")
            self.assertEqual(st2["quality"], "1080p30")
        finally:
            if tmp_cfg.exists():
                tmp_cfg.unlink()

    def test_cross_platform_capture_helpers(self) -> None:
        from obsbot_console.platform_media import (
            build_ffmpeg_input_args,
            detect_capture_backend,
            parse_arecord_output,
            parse_avfoundation_output,
            parse_dshow_output,
            parse_macos_camera_usb_info,
        )

        sp_json = json.dumps({
            "SPCameraDataType": [
                {"_name": "OBSBOT Tiny SE StreamCamera", "spcamera_unique-id": "0x11000003564feff"},
                {"_name": "OBSBOT Tiny SE StreamCamera", "spcamera_unique-id": "0x31000003564feff"},
                {"_name": "iPhone", "spcamera_unique-id": "4537FFCF-1B90-483A-AFDA-A4AA00000001"},
            ]
        })
        sp_parsed = parse_macos_camera_usb_info(sp_json)
        self.assertEqual([c["usb_bus"] for c in sp_parsed], [1, 3, None])

        self.assertEqual(detect_capture_backend("darwin"), "avfoundation")
        self.assertEqual(detect_capture_backend("linux"), "v4l2")
        self.assertEqual(detect_capture_backend("win32"), "dshow")

        av_text = (
            "[AVFoundation indev @ 0x1] AVFoundation video devices:\n"
            "[AVFoundation indev @ 0x1] [0] OBSBOT Tiny SE StreamCamera\n"
            "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n"
            "[AVFoundation indev @ 0x1] [1] OBSBOT Tiny SE Microphone\n"
        )
        av = parse_avfoundation_output(av_text)
        self.assertEqual(av["video"][0]["device_id"], "0")
        self.assertEqual(av["audio"][0]["index"], 1)

        dshow_text = (
            '[dshow @ 0x1] "OBSBOT Tiny SE StreamCamera" (video)\n'
            '[dshow @ 0x1]   Alternative name "@device_pnp_..."\n'
            '[dshow @ 0x1] "OBSBOT Tiny SE Microphone" (audio)\n'
        )
        ds = parse_dshow_output(dshow_text)
        self.assertEqual(ds["video"][0]["name"], "OBSBOT Tiny SE StreamCamera")
        self.assertEqual(ds["audio"][0]["name"], "OBSBOT Tiny SE Microphone")

        alsa_text = "card 2: SE [OBSBOT Tiny SE], device 0: USB Audio [USB Audio]\n"
        alsa = parse_arecord_output(alsa_text)
        self.assertEqual(alsa[0]["device_id"], "hw:2,0")

        v_mac = {"index": 0, "name": "OBSBOT", "device_id": "0"}
        a_mac = {"index": 1, "name": "OBSBOT Mic", "device_id": "1"}
        self.assertEqual(
            build_ffmpeg_input_args("avfoundation", v_mac, a_mac, 1280, 720, 30),
            ["-f", "avfoundation", "-pixel_format", "nv12", "-framerate", "30", "-video_size", "1280x720", "-i", "0:1"],
        )
        v_lin = {"index": 0, "name": "OBSBOT", "device_id": "/dev/video0"}
        a_lin = {"index": 0, "name": "OBSBOT Mic", "device_id": "hw:2,0"}
        self.assertEqual(
            build_ffmpeg_input_args("v4l2", v_lin, a_lin, 1280, 720, 30),
            ["-f", "v4l2", "-framerate", "30", "-video_size", "1280x720", "-i", "/dev/video0", "-f", "alsa", "-i", "hw:2,0"],
        )
        v_win = {"index": 0, "name": "OBSBOT Cam", "device_id": "OBSBOT Cam"}
        a_win = {"index": 0, "name": "OBSBOT Mic", "device_id": "OBSBOT Mic"}
        self.assertEqual(
            build_ffmpeg_input_args("dshow", v_win, a_win, 1280, 720, 30),
            ["-f", "dshow", "-framerate", "30", "-video_size", "1280x720", "-i", "video=OBSBOT Cam:audio=OBSBOT Mic"],
        )

    def test_cli_camera_selection(self) -> None:
        from obsbot_console.cli import _hoist_global_flags, _select_slot

        slots = [
            CameraSlotConfig(id="cam1", label="Front"),
            CameraSlotConfig(id="cam2", label="Desk"),
        ]
        self.assertEqual(_select_slot(slots, None)[1].id, "cam1")
        self.assertEqual(_select_slot(slots, "cam2")[1].id, "cam2")
        self.assertEqual(_select_slot(slots, "2")[1].id, "cam2")
        self.assertEqual(_select_slot(slots, "desk")[1].id, "cam2")
        with self.assertRaises(ValueError):
            _select_slot(slots, "cam9")
        self.assertEqual(_hoist_global_flags(["ptz", "get", "--cam", "cam2", "--pretty"]), ["--cam", "cam2", "--pretty", "ptz", "get"])
        self.assertEqual(_hoist_global_flags(["status", "--cam=2"]), ["--cam=2", "status"])

    def test_concurrent_save_config_and_non_obsbot_guard(self) -> None:
        import threading
        from obsbot_console.uvc import OBSBOTUVCController, UVCError

        ctrl = OBSBOTUVCController(usb_bus=-1, usb_address=-1)
        with self.assertRaises(UVCError):
            ctrl._ensure_handle()

        tmp_cfg = ROOT / "tests" / "_tmp_concurrent_cfg.json"
        errs: list[Exception] = []
        try:
            def _writer(i: int) -> None:
                try:
                    save_config(ConsoleConfig(listen_port=8766 + (i % 2)), tmp_cfg)
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=_writer, args=(i,)) for i in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errs, [])
            self.assertTrue(tmp_cfg.exists())
        finally:
            if tmp_cfg.exists():
                tmp_cfg.unlink()

    def test_worker_frame_sink_registration(self) -> None:
        from obsbot_console.worker import StreamMjpegWorker

        w = StreamMjpegWorker(ConsoleConfig())
        seen: list[bytes] = []
        def cb(frame: bytes, _pts: float | None) -> None:
            seen.append(frame)
        w.add_frame_sink(cb)
        w.add_frame_sink(cb)  # idempotent
        self.assertEqual(len(w._frame_sinks), 1)
        w.remove_frame_sink(cb)
        self.assertEqual(len(w._frame_sinks), 0)

    def test_media_recording_crash_detaches_worker_sink(self) -> None:
        from obsbot_console.recording import RecordingClock, RecordingFeed
        from obsbot_console.media import MediaManager
        from obsbot_console.worker import StreamMjpegWorker

        class _DeadProc:
            returncode = 1
            stdin = stdout = stderr = None
            def poll(self) -> int:
                return 1

        cfg = ConsoleConfig()
        w = StreamMjpegWorker(cfg)
        m = MediaManager(cfg, w)
        sink = RecordingFeed(RecordingClock(), 60)
        w.add_frame_sink(sink)
        w._subscribers = 1
        m._rec_proc = _DeadProc()  # type: ignore[assignment]
        m._rec_feed = sink

        st = m.recording_status()
        self.assertFalse(st["recording"])
        self.assertEqual(len(w._frame_sinks), 0)
        self.assertEqual(w._subscribers, 0)
        self.assertIsNotNone(sink._end)
        self.assertIsNone(m._rec_feed)

    def test_hotplug_strict_usb_and_device_id_guards(self) -> None:
        from obsbot_console.platform_media import resolve_device
        from obsbot_console.uvc import OBSBOTUVCController, UVCError

        # Strict USB binding must never fall back to libusb_open_device_with_vid_pid when unplugged
        uvc = OBSBOTUVCController(usb_bus=None, usb_address=None, strict_usb_binding=True)
        uvc._lib = object()  # type: ignore[assignment]
        with self.assertRaises(UVCError):
            uvc._ensure_handle()

        # Strict device_id must never steal another identical-name camera when target uniqueID is absent
        devs = [{"index": 0, "name": "OBSBOT Tiny SE StreamCamera", "device_id": "0x21400003564feff"}]
        self.assertIsNone(
            resolve_device(
                devs,
                "OBSBOT Tiny SE StreamCamera",
                preferred_index=0,
                preferred_device_id="0x31000003564feff",
                strict_device_id=True,
            )
        )
        self.assertEqual(
            resolve_device(
                devs,
                "OBSBOT Tiny SE StreamCamera",
                preferred_device_id="0x21400003564feff",
                strict_device_id=True,
            )["index"],
            0,
        )

    def test_hotplug_discover_pure_unplug_and_port_swap_by_serial(self) -> None:
        from unittest import mock
        from obsbot_console import http_api

        cfg = ConsoleConfig(
            cameras=[
                CameraSlotConfig(
                    id="cam1",
                    label="CAM 1",
                    video_index=0,
                    video_device_id="0x21400003564feff",
                    audio_index=1,
                    usb_bus=2,
                    usb_address=3,
                    usb_serial="SN_CAM1",
                ),
                CameraSlotConfig(
                    id="cam2",
                    label="CAM 2",
                    video_index=1,
                    video_device_id="0x31000003564feff",
                    audio_index=2,
                    usb_bus=3,
                    usb_address=1,
                    usb_serial="SN_CAM2",
                ),
            ]
        )

        # 1) Unplug cam2: cfg.cameras must NOT be mutated in place, and cam2 must become cleanly unbound
        cap_1 = {
            "backend": "avfoundation",
            "video": [{"index": 0, "name": "OBSBOT Tiny SE StreamCamera", "device_id": "0x21400003564feff", "usb_bus": 2}],
            "audio": [{"index": 1, "name": "OBSBOT Tiny SE Microphone"}],
        }
        usb_1 = [{"vid": 0x3564, "pid": 0xFEFF, "usb_bus": 2, "usb_address": 3}]
        with mock.patch.object(http_api, "list_capture_devices", return_value=cap_1), \
             mock.patch.object(http_api, "enumerate_obsbot_usb_devices", return_value=usb_1), \
             mock.patch.object(http_api, "_probe_usb_serial", side_effect=lambda _c, ud: "SN_CAM1" if ud["usb_bus"] == 2 else ""):
            slots = http_api.discover_camera_slots(cfg, force=True)

        # Original cfg.cameras[1] untouched (pure discovery!)
        self.assertEqual(cfg.cameras[1].usb_bus, 3)
        self.assertEqual(slots[0].usb_bus, 2)
        self.assertEqual(slots[0].video_device_id, "0x21400003564feff")
        self.assertIsNone(slots[1].usb_bus)
        self.assertIsNone(slots[1].video_index)
        self.assertEqual(slots[1].video_device_id, "")
        self.assertEqual(slots[1].usb_serial, "SN_CAM2")

        # 2) Replug both cameras with SWAPPED USB ports: hardware serial keeps cam1/cam2 from swapping!
        cap_swapped = {
            "backend": "avfoundation",
            "video": [
                {"index": 0, "name": "OBSBOT Tiny SE StreamCamera", "device_id": "0x31000003564feff", "usb_bus": 3},
                {"index": 1, "name": "OBSBOT Tiny SE StreamCamera", "device_id": "0x21400003564feff", "usb_bus": 2},
            ],
            "audio": [
                {"index": 1, "name": "OBSBOT Tiny SE Microphone"},
                {"index": 2, "name": "OBSBOT Tiny SE Microphone"},
            ],
        }
        usb_swapped = [
            {"vid": 0x3564, "pid": 0xFEFF, "usb_bus": 3, "usb_address": 5},
            {"vid": 0x3564, "pid": 0xFEFF, "usb_bus": 2, "usb_address": 7},
        ]
        with mock.patch.object(http_api, "list_capture_devices", return_value=cap_swapped), \
             mock.patch.object(http_api, "enumerate_obsbot_usb_devices", return_value=usb_swapped), \
             mock.patch.object(http_api, "_probe_usb_serial", side_effect=lambda _c, ud: "SN_CAM1" if ud["usb_bus"] == 3 else "SN_CAM2"):
            slots2 = http_api.discover_camera_slots(cfg, force=True)

        self.assertEqual(slots2[0].id, "cam1")
        self.assertEqual((slots2[0].usb_bus, slots2[0].usb_address), (3, 5))
        self.assertEqual(slots2[0].video_device_id, "0x31000003564feff")
        self.assertEqual(slots2[1].id, "cam2")
        self.assertEqual((slots2[1].usb_bus, slots2[1].usb_address), (2, 7))
        self.assertEqual(slots2[1].video_device_id, "0x21400003564feff")


if __name__ == "__main__":
    unittest.main()
