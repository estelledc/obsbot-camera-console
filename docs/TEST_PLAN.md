# OBSBOT 双路摄像头控制台 — 全面性能与稳定性测试计划

> **目标**：系统量化双路同款 OBSBOT Tiny SE 在不同画质/帧率、不同业务状态（待机、预览、拍照、单路录像、双路同录）、以及各项 AI/硬件功能下的 CPU、内存、带宽、延迟与同步精度，并沉淀可复用的基线数据，方便后续优化前后对比分析。

---

## 1. 测试环境与采样规范

### 1.1 环境基线采集项
- **主机硬件与系统**：CPU 型号、逻辑核心数、总内存、操作系统版本
- **运行时环境**：Python 版本、`ffmpeg` 路径与版本、`libusb` 路径
- **双摄硬件信息**：每台相机的 `id`、`firmware`、`usb_bus`、`usb_address`、`video_index`、`audio_index`

### 1.2 采样与统计口径
- **预热期（Warm-up）**：每次切换分辨率、帧率或录制状态后等待 `2.5s ~ 3.5s`，确保 `ffmpeg` 管线与帧率滑动窗口稳定后再采样。
- **重复采样**：
  - 资源占用（CPU% / RSS MB）：每项连续采样 **4 次（间隔 0.6s ~ 0.7s）**，分别统计 `server.py` 与所有子 `ffmpeg` 进程的 `avg / max`，同时记录 `ffmpeg` 进程数。
  - 接口延迟（ms）：高频读写接口连续执行 **3~5 次**，记录 `avg / min / max`。
  - 录像文件校验：通过 `ffprobe` 校验真实封装时长、视频编码、分辨率、帧率、音频采样率、声道数与文件大小。
- **无污染原则**：测试前自动备份当前画质、AI 模式、HDR、镜像与变焦配置；测试结束自动恢复原状并删除所有临时测试照片与录像文件。

---

## 2. 测试套件详细设计（T1 ~ T5）

### T1：预览画质 × 帧率性能矩阵

| 用例编号 | 场景 | 配置（`cam1` / `cam2`） | 核心采集指标 | 通过标准（SLA） |
| --- | --- | --- | --- | --- |
| T1.1 | 双路标清 | `480p30` / `480p30` | FPS, 单帧 KB, 带宽 MB/s, CPU%, RSS MB | 实际帧率 ≥ 27 fps，0 错误 |
| T1.2 | 双路高清 30 | `720p30` / `720p30` | 同上 | 实际帧率 ≥ 27 fps |
| T1.3 | 双路高清 60 | `720p60` / `720p60` | 同上 | 实际帧率 ≥ 54 fps |
| T1.4 | 双路高清 120 | `720p120` / `720p120` | 同上 | 记录真实软编帧率上限与 CPU |
| T1.5 | 双路全高清 30 | `1080p30` / `1080p30` | 同上 | 实际帧率 ≥ 27 fps |
| T1.6 | 双路全高清 60 | `1080p60` / `1080p60` | 同上 | 实际帧率 ≥ 54 fps |
| T1.7 | 双路全高清 100 | `1080p100` / `1080p100` | 同上 | 记录真实软编帧率上限与 CPU |
| T1.8 | 混搭档位 A | `1080p30` / `720p30` | 同上 | 双路均稳定满帧，无异分辨率花屏 |
| T1.9 | 混搭档位 B | `1080p60` / `720p30` | 同上 | 双路均稳定满帧，无异分辨率花屏 |

### T2：全业务运行状态性能测试

| 用例编号 | 状态场景 | 测试方法 | 核心采集指标 | 通过标准（SLA） |
| --- | --- | --- | --- | --- |
| T2.1 | 热路径单路拍照 | `1080p30` 预览中连续拍照 5 次 | `avg / min / max` 耗时 (ms)、JPEG 大小 | 平均耗时 < 50 ms，文件非空 |
| T2.2 | 热路径双路并发拍照 | 两路同时发起拍照，连续 3 轮 | 每轮双路完成总耗时 (ms) | 平均耗时 < 80 ms |
| T2.3 | `720p30` 双路预览 + 单路录像（含麦） | 录制 4 秒，`ffprobe` 校验 | CPU%、RSS、进程数、码率 | 3 个 `ffmpeg`，音视频轨完整 |
| T2.4 | `720p30` 双路预览 + 双路同录（含双麦） | 同步录制 4 秒，`ffprobe` 校验 | CPU%、RSS、4 进程、两路时长差 (ms) | 时长同步差 < 150 ms，两路完整 |
| T2.5 | `1080p30` 双路预览 + 单路录像（含麦） | 录制 4 秒，`ffprobe` 校验 | CPU%、RSS、进程数、码率 | 3 个 `ffmpeg`，音视频轨完整 |
| T2.6 | `1080p30` 双路预览 + 双路同录（含双麦） | 同步录制 4 秒，`ffprobe` 校验 | CPU%、RSS、4 进程、两路时长差 (ms) | 时长同步差 < 150 ms，两路完整 |
| T2.7 | `1080p30` 双路预览 + 双路静音同录 | `with_audio=false` 同步录制 4 秒 | 对比 T2.6 的 CPU/码率差异 | 无音频轨，同步差 < 150 ms |
| T2.8 | macOS 共享预览，`720p60` 双路同录 | 静音录制 15、30、60 秒，另测带麦 10 秒 | 两路视频 PTS、实际解码帧数、`frame_stats`、音视频轨时长 | 60 fps、视频时长差不超过 1 帧、队列零丢帧、解码帧数等于提交帧数。补帧和裁帧单列 |
| T2.9 | 新建采集进程，`720p60` 双路静音 | `python3 obsbotctl.py rec --all --no-audio --duration 8` | 检查预热和共同起止时间 | 两路各约 480 帧，时长差不超过 1 帧 |

用以下命令核对各文件。用视频轨帧数除以视频轨时长核算帧率，检查相邻视频帧 PTS 间隔是否接近 16.67 ms。另行核对画面内容和采集时刻，方法见[双录实测](BENCHMARK_REPORT.md#recording-720p60)。

```sh
ffprobe -v error -count_frames -show_entries stream=codec_name,start_time,duration,avg_frame_rate,nb_read_frames -of compact clip.mp4
ffprobe -v error -select_streams v:0 -show_entries frame=best_effort_timestamp_time -of csv=p=0 clip.mp4
ffprobe -v error -select_streams a:0 -show_entries frame=pts_time,nb_samples -of csv=p=0 clip.mp4
ffmpeg -v error -xerror -i clip.mp4 -map 0 -f null -
```

### T3：AI 与硬件功能延迟及算力影响测试

| 用例编号 | 测试项 | 测试方法 | 核心采集指标 |
| --- | --- | --- | --- |
| T3.1 | 读接口延迟 | 各连续 5 次：`/api/status`、`/api/devices`、`/api/ptz`、`/api/controls`、`/api/vendor/status` | `avg / min / max` (ms) |
| T3.2 | 云台控制延迟 | `ptz/step`（`+5°` / `-5°` 往返 3 轮） | `avg / min / max` (ms) |
| T3.3 | AI 模式切换延迟 | 依次切换 `off` -> `human` -> `group` -> `hand` | 每种模式耗时 (ms) & 回读校验 |
| T3.4 | 硬件开关延迟 | 往返测试 `hdr`、`mirror`、`face_ae`、`face_af`、`noise_reduction`、`auto_gain`、`zoom_factor` | 每项往返平均耗时 (ms) & 0 错误 |
| T3.5 | AI + HDR 主机算力影响 | `1080p30 × 2` 下对比 `AI=off+HDR=off`、`AI=human+HDR=off`、`AI=hand+HDR=off`、`AI=human+HDR=on` | CPU%、RSS、实际 FPS 对比 |
| T3.6 | 闪灯并发防重入 | 双线程同时调用 `/api/cameras/identify` | 1 个执行 + 1 个返回 `busy: true`，指示灯正常恢复 |

### T4：并发、快切与异常处理稳定性测试
- **T4.1**：12 线程并发 `POST /api/cameras/config` 写配置压测（要求 12/12 成功、0 异常）。
- **T4.2**：快速连续切画质（`480p30 -> 720p60 -> 1080p30`）验证零 `ffmpeg` 进程泄漏。
- **T4.3**：非法 `cam` / 非法 JSON / 缺 `slot` / 非法 `quality` / 路径穿越等边界状态码回归（`400` / `404` / `204`）。

### T5：进程、内存泄漏与浏览器真实视觉验收
- 对比测试前后 `server.py` RSS 内存增量、活跃 `ffmpeg` 进程数与 `server.log` 异常记录。
- 浏览器真实目视验收：**并排 / 主副 / 单路** 视图切换、异分辨率双路画面清晰度（无横条纹、无双影、无色彩错位）、零 JS 控制台错误与零 `>=400` 网络错误。
