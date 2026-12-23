"""Unit tests for obsbot-camera-console (no hardware required)."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from pathlib import Path

from obsbot_console.config import ConsoleConfig, load_presets, save_presets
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
        self.assertEqual(cfg.quality_spec()["width"], 1920)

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


if __name__ == "__main__":
    unittest.main()
