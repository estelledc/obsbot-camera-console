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
- **低延迟共享流 & 防掉电录像**：
  - 单 `ffmpeg`（`-fps_mode passthrough`）共享 MJPEG 预览，支持最高 **1080p 100fps** 与 **720p 120fps**，无人观看 20 秒自动停流。
  - 预览中毫秒级抓拍 JPEG，支持带内置麦克风的 fragmented MP4 录像与浏览器拖动播放（HTTP `Range`）。
- **Agent 友好 JSON CLI（`obsbotctl.py`）**：全量结构化 JSON 输出，支持 `obsbotctl commands` 机器自发现。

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

### Web 控制台快捷键

- `方向键` / `WASD`：云台步进转动
- `+` / `-`：变焦放大 / 缩小
- `0`：硬件云台回中
- `Space`：拍照保存

---

## 命令行（`obsbotctl.py`）

```bash
./obsbotctl.py --pretty commands                  # 列出全部命令与安全级别
./obsbotctl.py --pretty status                    # 设备连接与云台状态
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
./obsbotctl.py --pretty snap --label test
./obsbotctl.py --pretty rec --duration 5 --label clip
```

更多硬件寄存器与实测能力详见 [CAPABILITIES.md](CAPABILITIES.md)。

## 开源协议

[MIT](LICENSE)
