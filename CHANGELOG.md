# Changelog

All notable changes to this project will be documented in this file.

## [0.1.0] - 2026-12-22

### Added
- Zero-dependency Python stdlib backend using `ctypes` + `libusb-1.0` for direct USB/UVC control.
- Full OBSBOT Tiny SE (`3564:feff`) Extension Unit 2 vendor protocol: AI tracking (`off`/`group`/`human`/`hand`), hardware gestures, HDR, image mirror, Face AE/AF, sleep/wake, auto-sleep timer, status LED brightness, audio NR/AGC/pickup/sleep-mic, precise ISP zoom (`1.0x..4.0x`), hardware gimbal reset/reverse, smooth velocity control, firmware/serial readback, and 3-slot on-board hardware presets.
- Shared single-`ffmpeg` AVFoundation → MJPEG preview worker (`-fps_mode passthrough`) supporting up to `1080p 100fps` and `720p 120fps`.
- Instant JPEG snapshot capture and power-loss-safe fragmented MP4 recording with built-in microphone and HTTP `Range` playback.
- Self-contained dark broadcast Web UI (`index.html`), service manager (`start.sh`), and agent-ready JSON CLI (`obsbotctl.py`).
- GitHub Actions CI workflow and unit test suite.
