# OBSBOT Camera Console (`obsbot-camera-console`)

[![CI](https://github.com/estelledc/obsbot-camera-console/actions/workflows/ci.yml/badge.svg)](https://github.com/estelledc/obsbot-camera-console/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)](pyproject.toml)
[![Dependencies: Zero](https://img.shields.io/badge/Python%20Deps-Zero%20(stdlib%20only)-10b981.svg)](pyproject.toml)

**English** | [简体中文](README_CN.md)

A lightweight, **zero-Python-dependency** local Web Console and **agent-ready JSON CLI** for **OBSBOT USB PTZ cameras** (verified on **OBSBOT Tiny SE**, `3564:feff`) — **no OBSBOT Center software required**.

Control every hardware capability directly over USB via `libusb-1.0` (standard UVC + OBSBOT Extension Unit 2 vendor protocol), and preview/capture/record video & microphone audio locally via `ffmpeg`.

---

## Highlights

- **Zero Python Dependencies & Zero External CDNs**: Pure Python 3.9+ standard library (`ctypes` → `libusb-1.0`) + self-contained dark broadcast Web UI.
- **Full Hardware Control Without Official Software**:
  - **PTZ & Zoom**: Absolute/step pan (`-130°..+130°`), tilt (`-90°..+90°`), hardware gimbal reset, velocity joystick API, upside-down reverse, UVC zoom (`0..12`), and precise ISP digital zoom (`1.0x..4.0x`).
  - **AI Tracking & Hardware Gestures**: Switch AI modes (`off`, `human`, `group`, `hand`), toggle target lock / gesture zoom / dynamic zoom / direction flip, and configure gesture zoom factor (`1.0x..4.0x`).
  - **On-Board Hardware & Software Presets**: Save/recall all 3 on-board camera preset slots (`0..2`) plus unlimited named software presets.
  - **Image, Lens & Face Optimization**: Hardware HDR, image mirror, Face AE, Face AF, auto/manual focus, auto/manual exposure, gain, backlight compensation, brightness, contrast, saturation, sharpness, hue, white balance, and power-line frequency.
  - **Body & Audio Hardware**: One-click hardware sleep/wake, auto-sleep timer, status LED brightness (`0..3`), noise reduction, auto gain (AGC), mic-during-sleep, pickup distance, and firmware/serial readback.
- **Multi-Camera & Dual Identical OBSBOT Support**:
  - Automatic discovery and independent streaming (`/stream/<cam_id>.mjpg`) for 1, 2, or more OBSBOT cameras (even identical models with the same device name).
  - Hardware-verified video ↔ USB controller binding via macOS CoreMediaIO `uniqueID` (`locationID >> 24`) and Linux `v4l2` `busnum`, preventing same-name camera collisions or swapped PTZ controls.
  - Web UI supports **Split (2-up)**, **PiP**, and **Single** views, click / `1` / `2` focus switching, per-camera quality & microphone binding (or mute), LED identify blink, and one-click [dual MP4 recording](docs/BENCHMARK_REPORT.md#recording-720p60).
- **Cross-Platform Capture Abstraction**: Supports macOS (`avfoundation` with `-pixel_format nv12` & `uniqueID`), Linux (`v4l2` + ALSA/PulseAudio), and Windows (`dshow`).
- **Low-Latency Shared Video Fan-Out & Lossless-Safe Recording**:
  - Per-camera shared `ffmpeg` (`-fps_mode passthrough`) MJPEG stream supporting up to **1080p 100fps** and **720p 120fps**, with 20s idle auto-stop.
  - Instant (~1.4 ms) JPEG snapshots from active streams and power-loss-safe fragmented MP4 recording with independent or synchronized dual recording and HTTP `Range` browser playback.
- **Agent-Ready Multi-Camera JSON CLI (`obsbotctl`)**: Structured JSON output on stdout, machine-readable self-discovery (`obsbotctl commands`), `cameras` listing, `--cam <id>` targeting, and `rec --all`.

---

## Prerequisites

- **Python 3.9+** (standard library only, no `pip install` needed)
- **`libusb`**: `brew install libusb`
- **`ffmpeg`**: `brew install ffmpeg-full` (macOS 14+ requires FFmpeg 7.1+ to enumerate external UVC cameras via AVFoundation)
- **macOS Camera Permission**: Grant camera access to your terminal / host app when prompted.

---

## Quick Start

```bash
git clone https://github.com/estelledc/obsbot-camera-console.git
cd obsbot-camera-console

# Launch the local web console (default http://127.0.0.1:8766)
./start.sh

# Background daemon management
./start.sh --daemon --no-open
./start.sh status
./start.sh stop
./start.sh restart --daemon --no-open
./start.sh doctor
./start.sh ctl status --pretty
```

### Why 720p60 is the default

New cameras default to **720p60**. In a [Tiny SE test on macOS](docs/BENCHMARK_REPORT.md#preview-720p60), a detailed scene at 720p30 produced 34 frame gaps over 80 ms in 15 seconds. At 720p60 the camera delivered 60 fps with no such gaps. Both cameras also sustained 60 fps together. We chose 60 over 120 because it eliminated those pauses while sending about half as much MJPEG data.

On the macOS shared preview path, **Record All** and `rec --all` use a common video clock and each camera’s selected frame rate. A cold start waits for the cameras to settle. Check `frame_stats` in the stop response for queue drops, repeated frames and trims. [Dual recording tests](docs/BENCHMARK_REPORT.md#recording-720p60) cover file timing and estimated image offset separately. The cameras still expose independently.

For a [30-minute dual-mic recording](docs/BENCHMARK_REPORT.md#long-recording-720p60), start the local macOS console, check both microphone bindings and run `python3 obsbotctl.py rec --all --duration 1800`. The CLI reuses the console’s preview sessions. Audio and video share a host clock. Check `audio_stats` for silence inserted during gaps and the timing error of incoming samples.

Upgrading preserves saved per-camera settings. To switch an existing camera, select **720p 60fps** in its quality menu. If your device or connection cannot sustain 60 fps, **720p 30fps** remains available.

### Keyboard Shortcuts (Web UI)

- `1` / `2`: Switch active control camera
- `Arrow Keys` / `WASD`: Step gimbal pan/tilt on active camera
- `+` / `-`: Zoom in / out
- `0`: Hardware center gimbal
- `Space`: Capture JPEG snapshot on active camera

---

## Agent-Ready JSON CLI (`obsbotctl.py`)

```bash
# Self-discovery & multi-camera listing
./obsbotctl.py --pretty commands
./obsbotctl.py --pretty cameras

# Target a specific camera with --cam <id> (works before or after subcommand)
./obsbotctl.py --pretty --cam cam1 status
./obsbotctl.py --pretty ptz get --cam 2

# Status & full hardware readback (firmware, AI, HDR, gestures, audio, sleep)
./obsbotctl.py --pretty status
./obsbotctl.py --pretty vendor
./obsbotctl.py --pretty devices
./obsbotctl.py --pretty controls

# PTZ & Zoom
./obsbotctl.py --pretty ptz get
./obsbotctl.py --pretty ptz move --pan 20 --tilt 0 --zoom 2
./obsbotctl.py --pretty ptz step --dpan -15 --dtilt 5
./obsbotctl.py --pretty ptz center --reset-zoom
./obsbotctl.py --pretty zoom-factor 2.0

# AI tracking, HDR, mirror, sleep, LED, gestures, audio
./obsbotctl.py --pretty ai human          # off | human | group | hand
./obsbotctl.py --pretty hdr on            # on | off
./obsbotctl.py --pretty mirror on         # on | off
./obsbotctl.py --pretty sleep on          # on (sleep) | off (wake)
./obsbotctl.py --pretty light 2           # 0 (off) .. 3 (bright)
./obsbotctl.py --pretty gesture --all on --factor 2.0
./obsbotctl.py --pretty audio --nr on --agc on

# On-board 3-slot hardware presets & software presets
./obsbotctl.py --pretty hw-preset list
./obsbotctl.py --pretty hw-preset save 0 --name Front
./obsbotctl.py --pretty hw-preset goto 0
./obsbotctl.py --pretty preset save desk --name "Desk View"
./obsbotctl.py --pretty preset goto desk

# Snapshot & MP4 recording (single or synchronized all-camera recording)
./obsbotctl.py --pretty snap --cam cam1 --label test
./obsbotctl.py --pretty rec --cam cam2 --duration 5 --label clip
./obsbotctl.py --pretty rec --all --duration 5 --label sync
```

---

## Hardware Capabilities, Benchmarks & Protocol

- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): Cross-platform deployment guide (macOS / Linux / Windows, udev rules, launchd / systemd services, SSH remote access, and troubleshooting).
- [CAPABILITIES.md](CAPABILITIES.md): Verified UVC + Extension Unit 2 register map on **OBSBOT Tiny SE** (`3564:feff`).
- [docs/TEST_PLAN.md](docs/TEST_PLAN.md) & [docs/BENCHMARK_REPORT.md](docs/BENCHMARK_REPORT.md): Dual-camera T1–T5 performance, latency, concurrency, and visual QA benchmark results.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `OBSBOT_LISTEN_HOST` | `127.0.0.1` | Local HTTP bind address (keep loopback for safety) |
| `OBSBOT_PORT` | `8766` | Local HTTP listen port |
| `OBSBOT_QUALITY` | `720p60` | Default for newly discovered cameras (`1080p100`, `1080p60`, `1080p30`, `720p120`, `720p60`, `720p30`, `480p30`) |
| `OBSBOT_MJPEG_QUALITY` | `4` | `ffmpeg -q:v` JPEG quality (`1` best – `15` smallest) |
| `OBSBOT_FFMPEG` | auto-detect | Explicit path to `ffmpeg` binary |
| `OBSBOT_LIBUSB` | auto-detect | Explicit path to `libusb-1.0` shared library |

---

## Acknowledgments

Vendor Extension Unit 2 framing and Tiny SE register mappings are informed by community USB protocol research including [kenvandine/obscura](https://github.com/kenvandine/obscura).

## License

[MIT](LICENSE)
