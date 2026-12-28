# 部署指南（Deployment Guide）

本文档说明如何在新机器（macOS / Linux / Windows）上快速部署、配置和长期运行 `obsbot-camera-console`，以及多机迁移、远程访问与常见问题排查。

本项目采用 **纯 Python 3.9+ 标准库**（零 Python 第三方依赖），仅依赖系统级的 `libusb-1.0` 和 `ffmpeg`。

---

## 1. 环境要求

| 组件 | 最低要求 | 说明 |
| --- | --- | --- |
| **Python** | `3.9+` | 仅使用标准库，无需创建 venv 或 `pip install` 第三方包 |
| **libusb** | `libusb-1.0` | 通过 `ctypes` 直接发送 UVC / OBSBOT Extension Unit 2 控制指令 |
| **FFmpeg** | macOS 14+ 需 `7.1+`（推荐 `ffmpeg-full`）；Linux/Windows 任意较新版本 | 负责视频采集、MJPEG 推流与 MP4 录像 |
| **Xcode CLT（仅 macOS 推荐）** | 包含 `swiftc` | 自动编译 `obsbot_console/_macos_capture`，解决双台同款 OBSBOT 摄像头 `uniqueID` 精准绑定问题 |
| **硬件** | OBSBOT USB 摄像头（已全量实测 **OBSBOT Tiny SE** `3564:feff`） | 兼容已知 PID：`Tiny SE`、`Tiny 2`、`Tiny 2 Lite`、`Tiny 4K`、`Meet 2` |

> **提示**：使用前建议退出官方 **OBSBOT Center**，避免视频流或 USB 控制通道冲突。

---

## 2. 按操作系统安装依赖

### 2.1 macOS（Apple Silicon / Intel，主验证平台）

1. **安装依赖（Homebrew）**：
   ```bash
   brew install libusb ffmpeg-full
   ```
   > **为什么必须安装 `ffmpeg-full`？**  
   > macOS 14+ 上旧版或精简版 FFmpeg 可能无法通过 `AVFoundation` 枚举外置 UVC 摄像头。程序会自动优先检测 `/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg`。

2. **安装 Xcode Command Line Tools（双摄/多摄强烈推荐）**：
   ```bash
   xcode-select --install
   ```
   首次预览时，程序会自动使用 `swiftc` 将 `obsbot_console/macos_capture.swift` 编译为 `obsbot_console/_macos_capture`，通过 CoreMediaIO `uniqueID` 精准绑定每台物理摄像头（缺失 `swiftc` 时会自动回退到 `ffmpeg`）。

3. **授予系统权限**：
   首次运行 `./start.sh` 或 `./obsbotctl.py` 时，在系统弹窗中允许当前终端（Terminal / iTerm2 / VS Code 等）访问**相机**与**麦克风**。  
   若误点拒绝，可在 **系统设置 → 隐私与安全性 → 相机 / 麦克风** 中重新勾选对应终端应用，并重启终端。

---

### 2.2 Linux（Ubuntu / Debian / Fedora / Arch / 树莓派 ARM64）

1. **安装系统依赖**：
   - **Ubuntu / Debian / Raspberry Pi OS**：
     ```bash
     sudo apt update
     sudo apt install -y python3 libusb-1.0-0 ffmpeg alsa-utils v4l-utils
     ```
   - **Fedora / RHEL**：
     ```bash
     sudo dnf install -y python3 libusb1 ffmpeg alsa-utils v4l-utils
     ```
   - **Arch Linux**：
     ```bash
     sudo pacman -S --needed python libusb ffmpeg alsa-utils v4l-utils
     ```

2. **配置 USB 与音视频权限（关键，避免必须使用 `sudo`）**：
   将当前用户加入 `video`、`audio` 组：
   ```bash
   sudo usermod -aG video,audio "$USER"
   ```
   创建 udev 规则 `/etc/udev/rules.d/99-obsbot.rules`，允许普通用户通过 `libusb` 访问 OBSBOT（VID `3564`）：
   ```bash
   echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="3564", MODE="0666", TAG+="uaccess"' \
     | sudo tee /etc/udev/rules.d/99-obsbot.rules
   sudo udevadm control --reload-rules
   sudo udevadm trigger
   ```
   **重新插拔摄像头**并重新登录（使组权限生效）。

3. **验证库路径**：
   程序会自动查找 `/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0`、`/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0`、`/usr/lib/libusb-1.0.so`、`/usr/lib64/libusb-1.0.so.0`。  
   如果你的发行版路径不同，可通过 `OBSBOT_LIBUSB` 指定：
   ```bash
   export OBSBOT_LIBUSB="$(ldconfig -p | awk '/libusb-1\.0\.so/{print $NF; exit}')"
   ```

---

### 2.3 Windows（10 / 11）

1. **安装 Python 3.9+ 与 FFmpeg**：
   ```powershell
   winget install Python.Python.3.12
   winget install Gyan.FFmpeg
   ```
2. **准备 `libusb-1.0.dll`**：
   从 [libusb Releases](https://github.com/libusb/libusb/releases) 下载对应架构（通常为 `VS2022/MS64/dll/libusb-1.0.dll`）的 DLL，放到以下任一位置：
   - 项目根目录 `<repo>\libusb-1.0.dll`
   - `C:\Windows\System32\libusb-1.0.dll`
   - `C:\msys64\mingw64\bin\libusb-1.0.dll`
   - 或设置环境变量 `OBSBOT_LIBUSB` 指向完整路径。
3. **关于 Windows USB 控制通道说明**：
   Windows 下视频/音频采集走 DirectShow（`dshow`），而 `libusb-1.0` 发送 UVC/XU 控制指令需要底层 USB 访问权限（如 UsbDk 或接口级 WinUSB）。若使用 Zadig 替换驱动，请避免直接覆盖整个 Composite 设备，以免导致 DirectShow 无法识别摄像头画面。
4. **启动方式**：
   Windows 下直接使用 Python 启动（无需 `start.sh`）：
   ```powershell
   python server.py
   ```

---

## 3. 获取代码与启动

### 3.1 直接运行（推荐，零安装）

```bash
git clone https://github.com/estelledc/obsbot-camera-console.git
cd obsbot-camera-console

# 1. 健康检查（确认 libusb、ffmpeg 与摄像头已被识别）
./start.sh doctor

# 2. 前台启动（默认监听 http://127.0.0.1:8766 并自动打开浏览器）
./start.sh

# 3. 后台常驻启动（不自动弹浏览器）
./start.sh --daemon --no-open
```

常用运维命令：

```bash
./start.sh status                   # 查看运行状态与 PID
./start.sh stop                     # 停止后台服务
./start.sh restart --daemon --no-open  # 重启后台服务
./start.sh doctor                   # 检查设备与工具链状态
./start.sh ctl cameras --pretty     # 列出全部已发现机位与 USB 绑定
tail -f server.log                  # 查看服务日志
```

### 3.2 安装为系统命令（可选）

如果希望在任意目录直接使用 `obsbot-camera-console` 和 `obsbotctl` 命令，可通过可编辑模式（`-e`）安装：

```bash
pip install -e .

# 安装后可在任意目录调用
obsbotctl --pretty status
obsbot-camera-console
```

> **注意**：请务必使用 `-e`（editable 模式）而不是普通的 `pip install .`，因为程序会从源码仓库根目录读取 `index.html`，并在该目录下保存 `config.local.json`、`presets.local.json`、`server.log`、`captures/` 与 `recordings/`。

---

## 4. 环境变量与配置说明

以下环境变量可覆盖 `config.local.json` 中对应的全局设置。新发现的机位继承全局画质，已有机位沿用各自保存的画质。

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `OBSBOT_LISTEN_HOST` | `127.0.0.1` | HTTP 监听地址（默认仅本机回环，保障隐私安全） |
| `OBSBOT_PORT` | `8766` | HTTP 监听端口 |
| `OBSBOT_QUALITY` | `720p60` | 新机位默认画质（可选 `1080p100`、`1080p60`、`1080p30`、`720p120`、`720p60`、`720p30`、`480p30`） |
| `OBSBOT_MJPEG_QUALITY` | `4` | MJPEG 压缩质量（`1` 画质最高 ~ `15` 体积最小） |
| `OBSBOT_FFMPEG` | 自动检测 | 手动指定 `ffmpeg` 可执行文件路径 |
| `OBSBOT_LIBUSB` | 自动检测 | 手动指定 `libusb-1.0` 动态库路径 |

默认选择 `720p60` 是为了减少 Tiny SE 在复杂画面下出现的周期性停顿，详见[帧率对照实测](BENCHMARK_REPORT.md#preview-720p60)。升级后若仍显示 `720p30`，请先停止对应机位的录像，再在画质菜单选择 **720p 60fps**。切档会短暂重启该路预览，等待几秒后检查实收帧率。无需删除配置文件或重新绑定设备。不支持 60 fps 的设备可以继续使用 `720p30`。

以下命令将新机位默认画质设为 `1080p30`，并在端口 `8767` 后台启动。

```bash
OBSBOT_PORT=8767 OBSBOT_QUALITY=1080p30 ./start.sh --daemon --no-open
```

---

## 5. 开机自启 / 后台服务托管

### 5.1 macOS（`launchd` LaunchAgent）

创建 `~/Library/LaunchAgents/com.obsbot.camera-console.plist`（将 `/path/to/obsbot-camera-console` 与 `/usr/bin/python3` 替换为实际路径，可用 `which python3` 查看）：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.obsbot.camera-console</string>
  <key>WorkingDirectory</key>
  <string>/path/to/obsbot-camera-console</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>/path/to/obsbot-camera-console/server.py</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/opt/ffmpeg-full/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>OBSBOT_LISTEN_HOST</key>
    <string>127.0.0.1</string>
    <key>OBSBOT_PORT</key>
    <string>8766</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/obsbot-camera-console.launchd.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/obsbot-camera-console.launchd.log</string>
</dict>
</plist>
```

> 应用自身会通过日志轮转直接写入 `<repo>/server.log`，因此 `launchd` 的标准输出/错误日志单独写到 `/tmp/obsbot-camera-console.launchd.log`，避免与 `server.log` 并发写冲突。

加载并启动：

```bash
launchctl load -w ~/Library/LaunchAgents/com.obsbot.camera-console.plist
# 停止并卸载：
# launchctl unload -w ~/Library/LaunchAgents/com.obsbot.camera-console.plist
```

> **macOS 权限提示**：若 `launchd` 后台拉起的 `python3` 无法获取相机画面，说明 macOS TCC 权限未授予该 `python3` 可执行文件。可在交互式终端使用 `./start.sh --daemon --no-open` 启动，或在“隐私与安全性”中确认对应宿主权限。

---

### 5.2 Linux（`systemd` 用户服务）

创建 `~/.config/systemd/user/obsbot-camera-console.service`（替换 `/path/to/obsbot-camera-console`）：

```ini
[Unit]
Description=OBSBOT Camera Console
After=network.target sound.target

[Service]
Type=simple
WorkingDirectory=/path/to/obsbot-camera-console
Environment=OBSBOT_LISTEN_HOST=127.0.0.1
Environment=OBSBOT_PORT=8766
ExecStart=/usr/bin/python3 /path/to/obsbot-camera-console/server.py
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

启用并启动：

```bash
systemctl --user daemon-reload
systemctl --user enable --now obsbot-camera-console.service
systemctl --user status obsbot-camera-console.service

# 如需用户未登录时也常驻运行：
sudo loginctl enable-linger "$USER"
```

---

## 6. 远程访问与安全建议

本项目**默认仅监听 `127.0.0.1:8766`**，且**未内置登录鉴权**。切勿直接将端口暴露到公网。

### 推荐方式 A：SSH 端口转发（最安全、零配置）

在需要查看画面的电脑上执行：

```bash
ssh -N -L 8766:127.0.0.1:8766 user@<摄像头所在主机IP>
```

然后在本地浏览器直接打开 `http://127.0.0.1:8766` 即可控制和预览远程摄像头。

### 推荐方式 B：内网安全隧道（Tailscale / WireGuard）或反向代理

如果确需局域网其他设备直接访问：

1. 可通过 `OBSBOT_LISTEN_HOST=0.0.0.0`（或仅绑定内网隧道 IP，如 Tailscale IP）监听。
2. 强烈建议前置 Nginx / Caddy 提供 **HTTPS + Basic Auth** 鉴权，并配合防火墙限制来源 IP。

---

## 7. 迁移到另一台机器时的注意事项

项目目录中以下本地运行文件已被 `.gitignore` 忽略，**打包或拷贝目录到其他机器时请注意区分**：

| 文件 / 目录 | 是否建议拷贝到新机器 | 说明 |
| --- | --- | --- |
| `config.local.json` | **不要拷贝** | 包含原机器的 USB 总线/地址、macOS `uniqueID`、设备索引与本机工具路径。新机器首次启动会自动重新发现并生成（权限 `0600`） |
| `obsbot_console/_macos_capture` | **不要拷贝** | 本机编译的原生二进制（Apple Silicon 与 Intel 不兼容）。若跨架构拷贝目录，请先删除该文件让新机器自动重编 |
| `.server.pid` / `server.log` | **不要拷贝** | 原机器的进程号与日志 |
| `presets.local.json` | 可选拷贝 | 软件 PTZ 预设位（云台角度与变焦值），如果新机器摄像头摆放一致可直接复用 |
| `captures/`、`recordings/` | 按需备份 | 历史抓拍图片与录像文件 |

---

## 8. 部署后验证清单

在新机器完成部署后，依次执行以下命令确认全部功能正常：

```bash
# 1. 运行单元测试（不依赖硬件）
python3 -m unittest discover -s tests

# 2. 检查工具链与摄像头连接状态
./obsbotctl.py --pretty status

# 3. 检查所有已发现的摄像头与 USB/音视频绑定
./obsbotctl.py --pretty cameras
./obsbotctl.py --pretty devices

# 4. 测试抓拍一张照片（保存在 captures/）
./obsbotctl.py --pretty snap --label deploy_check
```

若 `status` 中 `connected: true`、`ffmpeg` 与 `libusb` 路径有效，且 `snap` 成功输出图片路径，即表示部署成功。

---

## 9. 常见问题排查

| 现象 | 可能原因 | 解决方法 |
| --- | --- | --- |
| `libusb not found` | 未安装 `libusb-1.0` 或库路径不在默认候选列表 | 安装 `libusb`，或设置 `OBSBOT_LIBUSB=/实际路径/libusb-1.0.*` |
| macOS 找不到外置 OBSBOT 视频设备 | 使用了系统旧版或非 `ffmpeg-full` 的 FFmpeg | 运行 `brew install ffmpeg-full`，或显式设置 `OBSBOT_FFMPEG=/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg` |
| macOS 预览黑屏或报权限错误 | 终端未获得相机/麦克风权限 | 在“系统设置 → 隐私与安全性 → 相机/麦克风”中授权当前终端并重启 |
| Linux 报 `LIBUSB_ERROR_ACCESS` / 权限不足 | 缺少 udev 规则或未重新插拔设备 | 按 2.2 节添加 `/etc/udev/rules.d/99-obsbot.rules`，重载规则并重新插拔摄像头 |
| 双台同款摄像头画面错位或无法同时开流 | macOS 未编译 `_macos_capture`，或双摄接在同一 USB Hub 带宽不足 | macOS 安装 `xcode-select --install` 并删除旧 `_macos_capture` 重启；高帧率双摄建议插到不同 USB 根端口 |
| 端口冲突 `Address already in use` | `8766` 端口被占用 | 使用 `OBSBOT_PORT=8767 ./start.sh` 更换端口，或先执行 `./start.sh stop` |
