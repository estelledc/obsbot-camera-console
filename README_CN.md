# OBSBOT Camera Console (`obsbot-camera-console`)

[![CI](https://github.com/estelledc/obsbot-camera-console/actions/workflows/ci.yml/badge.svg)](https://github.com/estelledc/obsbot-camera-console/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)](pyproject.toml)
[![Dependencies: Zero](https://img.shields.io/badge/Python%20Deps-Zero%20(stdlib%20only)-10b981.svg)](pyproject.toml)

[English](README.md) | **简体中文**

**免装 OBSBOT Center**、**零 Python 第三方依赖**的 OBSBOT USB 云台摄像头本地 Web 控制台 + Agent 友好 JSON CLI（已在 **OBSBOT Tiny SE** `3564:feff` 实机全量验证）。

直接通过本机 `libusb-1.0` 走标准 UVC 与 OBSBOT 私有 Extension Unit 2 协议操控全部硬件功能，通过 `ffmpeg` 进行低延迟本地预览、拍照与带声音录像。

---

## 核心特性

- **零 Python 第三方依赖 & 零外网资源**：纯 Python 3.9+ 标准库（`ctypes` 直调 `libusb-1.0`）+ 自包含暗色广电风单页 Web 控制台。
- **免官方软件调用全部硬件功能**：
  - **云台与变焦**：绝对/步进水平（`-130°..+130°`）与俯仰（`-90°..+90°`）、硬件真复位、倒装翻转、UVC 变焦（`0..12`）与连续 ISP 精确变焦（`1.0x..4.0x`）。
  - **AI 自动追踪与硬件手势**：切换 AI 追踪模式（`关闭 / 人像 / 群组 / 手部`）、手势锁定目标/变焦/动态变焦/方向反转/手势倍率（`1.0x..4.0x`）。
  - **机内硬件预设位 + 软件预设位**：支持摄像头机内自带 3 个硬件预设槽位（断电不丢）与不限量软件预设位。
  - **画质、镜头与人脸优化**：硬件 HDR、画面镜像、人脸自动曝光、人脸自动对焦、自动/手动对焦、曝光、增益、背光补偿、亮度/对比度/饱和度/锐度/色调、色温白平衡、抗闪烁频率。
  - **机身与麦克风硬件**：一键主动休眠/唤醒、自动休眠时长、指示灯亮度（`0..3`）、音频降噪、自动增益（AGC）、休眠保麦、拾音距离、固件版本与序列号读取。
- **多摄 / 双路同款 OBSBOT 深度支持**：
  - 自动发现并独立推流（`/stream/<cam_id>.mjpg`）多台同款或不同款 OBSBOT，支持 **并排 / 主副 / 单路** 视图一键切换、点击或 `1`/`2` 快捷键切换焦点控制。
  - 通过 macOS CoreMediaIO `uniqueID`（`locationID >> 24`）与 Linux `v4l2` `busnum` 自动将每路视频精准绑定到对应的物理 USB 控制句柄，彻底避免同款多机画面与云台错位或花屏。
  - 支持每路独立画质、独立麦克风绑定（含静音）、机身闪灯识别、单路独立录像以及[**一键双路并发同录**](docs/BENCHMARK_REPORT.md#recording-720p60)。
- **跨平台采集抽象**：支持 macOS（`avfoundation` + `-pixel_format nv12` + `uniqueID`）、Linux（`v4l2` + ALSA/PulseAudio）与 Windows（`dshow`）。
- **低延迟共享流 & 防掉电录像**：
  - 每路独立共享 `ffmpeg`（`-fps_mode passthrough`）MJPEG 预览，支持最高 **1080p 100fps** 与 **720p 120fps**，无人观看 20 秒自动停流。
  - 预览中约 `1.4 ms` 热路径抓拍 JPEG，支持带内置麦克风的 fragmented MP4 录像与浏览器拖动播放（HTTP `Range`）。
- **Agent 友好多摄 JSON CLI（`obsbotctl.py`）**：全量结构化 JSON 输出，支持 `commands` 机器自发现、`cameras` 多机枚举、`--cam <id>` 指定机位以及 `rec --all` 双路同录。

---

## 前置条件

- **Python 3.9+**（仅标准库，无需 `pip install`）
- **`libusb`**：`brew install libusb`
- **`ffmpeg`**：`brew install ffmpeg-full`（macOS 14+ 需 FFmpeg 7.1+ 才能通过 AVFoundation 枚举外置 UVC 摄像头）
- **macOS 相机权限**：首次使用时允许当前终端/应用访问相机。

---

## 快速开始

```bash
git clone https://github.com/estelledc/obsbot-camera-console.git
cd obsbot-camera-console

# 启动本地 Web 控制台（默认 http://127.0.0.1:8766）
./start.sh

# 后台常驻管理
./start.sh --daemon --no-open
./start.sh status
./start.sh stop
./start.sh restart --daemon --no-open
./start.sh doctor
./start.sh ctl status --pretty
```

### 为什么默认使用 720p60

新机位默认使用 **720p60**。在 [macOS 双台 Tiny SE 实测](docs/BENCHMARK_REPORT.md#preview-720p60)中，画面细节较多时，720p30 在 15 秒内出现了 34 次超过 80 毫秒的帧间隔。切换到 720p60 后，实收达到 60 fps，这类停顿降为零。两台同时预览也都跑到了 60 fps。720p120 同样流畅，但实测预览数据量约为 720p60 的两倍。

macOS 复用预览流录制时，网页同录和 `rec --all` 共用视频时钟，按各机位设置的帧率输出。冷启动会先等待相机稳定。停止录像返回的 `frame_stats` 会列出队列丢帧、补帧和裁帧数。两台相机仍然独立曝光，详见[双录实测的文件时长差与画面偏差](docs/BENCHMARK_REPORT.md#recording-720p60)。

在 macOS 上先启动本机控制台，再用 `python3 obsbotctl.py rec --all --duration 1800`，可让网页预览和定时录像共用采集进程。先确认两路都已绑定麦克风。录制时两路音视频按同一主机时钟对齐，音频缺口会补静音。可从 `audio_stats` 查看补静音量和时间误差，详见[30 分钟双摄带麦实测](docs/BENCHMARK_REPORT.md#long-recording-720p60)。

升级会保留各机位已保存的画质。已有机位可在控制台的画质菜单中逐台选择 **720p 60fps**。设备或网络带宽有限时，仍可选择 **720p 30fps**。

### Web 控制台快捷键

- `1` / `2`：快速切换当前控制机位
- `方向键` / `WASD`：当前机位云台步进转动
- `+` / `-`：变焦放大 / 缩小
- `0`：硬件云台回中
- `Space`：当前机位拍照保存

---

## 命令行（`obsbotctl.py`）

```bash
./obsbotctl.py --pretty commands                  # 列出全部命令与安全级别
./obsbotctl.py --pretty cameras                   # 列出全部已连接机位与 USB 绑定
./obsbotctl.py --pretty --cam cam1 status         # 指定机位查看状态（--cam 前后置均可）
./obsbotctl.py --pretty ptz get --cam 2           # 简写 --cam 2 查询 CAM 2 云台位置
./obsbotctl.py --pretty vendor                    # 读取固件、AI、HDR、手势、音频、休眠状态
./obsbotctl.py --pretty ptz move --pan 20 --tilt 0 --zoom 2
./obsbotctl.py --pretty ptz center --reset-zoom
./obsbotctl.py --pretty zoom-factor 2.0
./obsbotctl.py --pretty ai human                  # off | human | group | hand
./obsbotctl.py --pretty hdr on                    # on | off
./obsbotctl.py --pretty mirror on                 # on | off
./obsbotctl.py --pretty sleep on                  # on（休眠）/ off（唤醒）
./obsbotctl.py --pretty light 2                   # 指示灯亮度 0..3
./obsbotctl.py --pretty gesture --all on --factor 2.0
./obsbotctl.py --pretty audio --nr on --agc on
./obsbotctl.py --pretty hw-preset save 0 --name 正面
./obsbotctl.py --pretty hw-preset goto 0
./obsbotctl.py --pretty snap --cam cam1 --label test
./obsbotctl.py --pretty rec --cam cam2 --duration 5 --label clip
./obsbotctl.py --pretty rec --all --duration 5 --label sync
```

更多部署细节（macOS / Linux / Windows、udev 权限、后台自启、SSH 远程访问、跨机迁移与排查）详见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)；硬件寄存器与实测性能详见 [CAPABILITIES.md](CAPABILITIES.md)、[docs/TEST_PLAN.md](docs/TEST_PLAN.md) 与 [docs/BENCHMARK_REPORT.md](docs/BENCHMARK_REPORT.md)。

## 开源协议

[MIT](LICENSE)
