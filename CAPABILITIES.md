# Verified Hardware Capabilities

All capabilities below were probed and verified on a live **OBSBOT Tiny SE** (`VID 0x3564`, `PID 0xfeff`, firmware `6.4.3.4`) on macOS without installing OBSBOT Center.

## 1. Video & Audio Streams (AVFoundation / `ffmpeg`)

| Resolution | Supported Frame Rates |
| --- | --- |
| `1920x1080` | 15, 20, 24, 25, 29, 30, 50, 59, 60, **100 fps** |
| `1280x720` | 15, 20, 24, 25, 29, 30, 50, 59, 60, **120 fps** |
| `640x480` | 15, 20, 24, 25, 30 fps |
| `640x360` | 15, 20, 24, 25, 30 fps |

- Audio device: `OBSBOT Tiny SE Microphone` (USB Audio Class).
- **Note**: When no video stream is open, the gimbal rests in a downward sleep pose (~`-84°` tilt) and ignores UVC PTZ writes until awakened by opening the stream or sending the XU wake command.

## 2. Standard UVC Controls (`libusb-1.0`, Interface 0)

### Camera Terminal (Unit 1)

| Control | Selector | Range | Default | Notes |
| --- | --- | --- | --- | --- |
| `ae_mode` | `0x02` | `0..2` | `2` | Auto-exposure mode |
| `exposure` | `0x04` | `1..2500` | `330` | Exposure time (absolute) |
| `focus` | `0x06` | `0..100` | `0` | Manual focus position |
| `focus_auto` | `0x08` | `0 / 1` | `1` | Auto focus toggle |
| `zoom` | `0x0B` | `0..12` | `0` | UVC zoom steps |
| `pan_tilt` | `0x0D` | Pan `-468000..468000` (`±130°`), Tilt `-324000..324000` (`±90°`) | `(0, 0)` | Arcseconds (`3600 = 1°`) |
| `roll` | `0x0F` | `-180..180` | `0` | Roll angle |

### Processing Unit (Unit 3)

| Control | Selector | Range | Default |
| --- | --- | --- | --- |
| `backlight` | `0x01` | `0..18` | `9` |
| `brightness` | `0x02` | `0..100` | `50` |
| `contrast` | `0x03` | `0..100` | `50` |
| `gain` | `0x04` | `1..128` | `1` |
| `power_line_freq` | `0x05` | `0..3` | `3` |
| `hue` | `0x06` | `0..100` | `50` |
| `saturation` | `0x07` | `0..100` | `50` |
| `sharpness` | `0x08` | `0..100` | `50` |
| `wb_temp` | `0x0A` | `2000..10000` K | `5000` |
| `wb_auto` | `0x0B` | `0 / 1` | `1` |

## 3. OBSBOT Vendor Extension Unit (Unit 2)

- GUID: `9a1e7291-6843-4683-6d92-39bc7906ee49`
- Packet length: `60` bytes
- **Selector 2**: Dual-CRC16/USB framed commands & queries (`magic=0xAA`)
- **Selector 6**: Short settings `[id, len, value...]` and 60-byte live status block readback

### Verified Vendor Features

| Feature | Channel | Readback |
| --- | --- | --- |
| Firmware version & Serial number | Sel 2 (`dst=0x0D`, `0804` / `C818`) | Query response |
| AI Tracking (`off` / `group` / `human` / `hand`) | Sel 6 (`id=0x16`, `u16`) | `status[24]` |
| Hardware HDR | Sel 6 (`id=0x01`, `u8`) | `status[6]` |
| Image Mirror | Sel 6 (`id=0x14`, `u8`) | `status[19]` |
| Face Auto Exposure / Face Auto Focus | Sel 6 (`0x03`) / Sel 2 (`dst=0x02`, `0236`) | `status[7]` / `status[13]` |
| Sleep / Wake | Sel 2 (`dst=0x02`, `C2A0`, `u32`) | `status[2]` |
| Auto-sleep toggle & timeout (sec) | Sel 6 (`id=0x0B`, `i16`) | `status[10..12]` |
| Status LED brightness (`0..3`) | Sel 6 (`id=0x1A`, `u8`) | `status[33]` |
| Audio Noise Reduction / AGC / Mic-in-sleep / Pickup | Sel 6 (`0x0A` / `0x17` / `0x13` / `0x1B`) | `status[8, 25, 16, 34]` |
| Gestures (Target / Zoom / Dynamic Zoom / Flip / Factor) | Sel 2 (`dst=0x04`, `C430` / `4431` / `4433` / `C433` / `4432`) | Query `0401` |
| Precise ISP Digital Zoom (`1.0x..4.0x`) | Sel 2 (`dst=0x02`, `4219`, `u32 x100`) | Query `0468` (`f32`) |
| Hardware Gimbal Reset & Reverse | Sel 2 (`dst=0x04`, `8438`+`0439` / `843B`) | — |
| Smooth Gimbal Velocity | Sel 2 (`dst=0x04`, `8464`, `3xf32`) | — |
| On-Board 3-Slot Hardware Presets (`0..2`) | Sel 2 (`dst=0x04`, `4439` / `843A` / `C439` / `043B`) | Query `043B` |
