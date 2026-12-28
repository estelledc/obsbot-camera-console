# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Changed
- Default capture quality is now **720p60**. In a [Tiny SE preview test](docs/BENCHMARK_REPORT.md#preview-720p60), switching from 30 to 60 fps eliminated repeated long frame gaps in a detailed scene. New cameras inherit the global quality setting. Existing cameras keep their saved presets, including `720p30`.

### Fixed
- Fixed intermittent 25 fps MP4 output from 60 fps MJPEG on the macOS shared capture path. FFmpeg now uses the selected rate and frame order instead of pipe arrival time.
- Web and CLI batch recordings now wait for shared capture to warm up, use common start and stop times and drain queued frames. The stop response reports repeated, trimmed and dropped frames. See the [dual-camera results](docs/BENCHMARK_REPORT.md#recording-720p60).
- Fixed a [long recording stall and audio offset on macOS](docs/BENCHMARK_REPORT.md#long-recording-720p60). The native helper now starts microphone capture before the shared origin and aligns stereo PCM at 48 kHz. Small gaps are filled with silence and counted. Both FFmpeg inputs end at a common cutoff. The console reports stalled encoders.
- macOS timed CLI recordings reuse a running loopback console so reopening previews does not open a second camera session. The recorder uses the closest available frames on either side of a missing interval.

## [0.2.0] - 2026-12-24

### Added
- **Multi-camera / dual identical OBSBOT support**:
  - Automatic multi-camera discovery (`CameraSlotConfig`, `CameraUnit`) with per-camera MJPEG streams (`/stream/<cam_id>.mjpg`), independent PTZ/AI/UVC controls, independent snapshots/recordings, and synchronized dual MP4 recording (`/api/record/start-all`, `/api/record/stop-all`, ~14 ms sync skew).
  - Direct `libusb_get_device_list()` enumeration by USB `(bus, address)` and macOS CoreMediaIO `uniqueID` / Linux `v4l2` busnum hardware correlation so identical cameras never collide or swap video/control bindings.
  - Multi-view Web UI (`index.html`) supporting **Split (2-up)**, **PiP**, and **Single** layouts, click/`1`/`2` focus switching, per-camera audio binding (including mute), LED identify blink, hardware USB auto-alignment, and media library folder open/delete.
  - Multi-camera CLI (`obsbotctl.py --cam <id>`, `cameras` subcommand, `rec --all`, and flexible `--cam` flag placement).
- **Cross-platform capture abstraction** (`obsbot_console/platform_media.py`): supports macOS (`avfoundation` with `-pixel_format nv12` and `uniqueID`), Linux (`v4l2` + `alsa`/`pulse`), and Windows (`dshow`).
- **Performance & QA documentation**: added `docs/TEST_PLAN.md` and `docs/BENCHMARK_REPORT.md`.

### Fixed
- Prevented dual-camera same-name AVFoundation process index collision and NV12/UYVY422 stride corruption (split/scanline distortion) by binding `ffmpeg` to macOS hardware `uniqueID` with `-pixel_format nv12` (also cutting high-fps preview CPU usage by ~44-45%).
- Serialized `StreamMjpegWorker` lifecycle with generation tracking and watchdog fix to prevent orphaned `ffmpeg` processes and browser HTTP/1.1 connection exhaustion.
- Eliminated `SIGTERM` signal-handler shutdown deadlock and parallelized multi-camera shutdown.
- Made `save_config()` / `save_presets()` thread-safe under concurrent writes, added non-reentrant lock for `identify_blink()`, guarded frontend async sidebar updates against camera-switch races, and improved `set_ai_mode()` hardware readback settle logic.

## [0.1.0] - 2026-12-22

### Added
- Zero-dependency Python stdlib backend using `ctypes` + `libusb-1.0` for direct USB/UVC control.
- Full OBSBOT Tiny SE (`3564:feff`) Extension Unit 2 vendor protocol: AI tracking (`off`/`group`/`human`/`hand`), hardware gestures, HDR, image mirror, Face AE/AF, sleep/wake, auto-sleep timer, status LED brightness, audio NR/AGC/pickup/sleep-mic, precise ISP zoom (`1.0x..4.0x`), hardware gimbal reset/reverse, smooth velocity control, firmware/serial readback, and 3-slot on-board hardware presets.
- Shared single-`ffmpeg` AVFoundation → MJPEG preview worker (`-fps_mode passthrough`) supporting up to `1080p 100fps` and `720p 120fps`.
- Instant JPEG snapshot capture and power-loss-safe fragmented MP4 recording with built-in microphone and HTTP `Range` playback.
- Self-contained dark broadcast Web UI (`index.html`), service manager (`start.sh`), and agent-ready JSON CLI (`obsbotctl.py`).
- GitHub Actions CI workflow and unit test suite.
