"""Configuration, preset persistence, and local tool discovery (stdlib only)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

_FILE_LOCK = threading.Lock()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.local.json"
DEFAULT_PRESETS_PATH = PROJECT_ROOT / "presets.local.json"
DEFAULT_CAPTURES_DIR = PROJECT_ROOT / "captures"
DEFAULT_RECORDINGS_DIR = PROJECT_ROOT / "recordings"

OBSBOT_VID = 0x3564
OBSBOT_KNOWN_PIDS = {
    0xFEFF: "OBSBOT Tiny SE",
    0xFEF8: "OBSBOT Tiny 2",
    0xFEF9: "OBSBOT Tiny 2 Lite",
    0xFEFC: "OBSBOT Tiny 4K",
    0xFEFA: "OBSBOT Meet 2",
}

# Tiny SE preview stalled at 720p30 in detailed scenes. See docs/BENCHMARK_REPORT.md.
DEFAULT_QUALITY = "720p60"
QUALITY_PRESETS: dict[str, dict[str, Any]] = {
    "1080p100": {"width": 1920, "height": 1080, "fps": 100, "label": "1080p 100fps"},
    "1080p60": {"width": 1920, "height": 1080, "fps": 60, "label": "1080p 60fps"},
    "1080p30": {"width": 1920, "height": 1080, "fps": 30, "label": "1080p 30fps"},
    "720p120": {"width": 1280, "height": 720, "fps": 120, "label": "720p 120fps"},
    "720p60": {"width": 1280, "height": 720, "fps": 60, "label": "720p 60fps"},
    "720p30": {"width": 1280, "height": 720, "fps": 30, "label": "720p 30fps"},
    "480p30": {"width": 640, "height": 480, "fps": 30, "label": "480p 30fps"},
}


def find_libusb() -> str | None:
    env_path = os.environ.get("OBSBOT_LIBUSB")
    if env_path and Path(env_path).exists():
        return env_path
    candidates = [
        "/opt/homebrew/lib/libusb-1.0.dylib",
        "/usr/local/lib/libusb-1.0.dylib",
        "/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0",
        "/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0",
        "/usr/lib/libusb-1.0.so",
        "/usr/lib64/libusb-1.0.so.0",
    ]
    if sys.platform.startswith("win"):
        candidates = [
            str(PROJECT_ROOT / "libusb-1.0.dll"),
            r"C:\Windows\System32\libusb-1.0.dll",
            r"C:\msys64\mingw64\bin\libusb-1.0.dll",
        ] + candidates
    for p in candidates:
        if Path(p).exists():
            return p
    return None


def _ffmpeg_lists_external(ffmpeg_bin: str) -> bool:
    if not sys.platform.startswith("darwin"):
        return True
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return "OBSBOT" in proc.stderr
    except Exception:
        return False


_FFMPEG_CACHE: str | None = None


def find_ffmpeg() -> str:
    global _FFMPEG_CACHE
    env_path = os.environ.get("OBSBOT_FFMPEG")
    if env_path and Path(env_path).exists():
        return env_path
    if _FFMPEG_CACHE and Path(_FFMPEG_CACHE).exists():
        return _FFMPEG_CACHE
    candidates = [
        "/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg",
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    ]
    which_ff = shutil.which("ffmpeg")
    if which_ff and which_ff not in candidates:
        candidates.append(which_ff)
    existing = [p for p in candidates if Path(p).exists()]
    if sys.platform.startswith("darwin"):
        for p in existing:
            if _ffmpeg_lists_external(p):
                _FFMPEG_CACHE = p
                return p
    _FFMPEG_CACHE = existing[0] if existing else "ffmpeg"
    return _FFMPEG_CACHE


@dataclass
class CameraSlotConfig:
    id: str = "cam1"
    label: str = "CAM 1"
    vid: int = OBSBOT_VID
    pid: int = 0xFEFF
    video_index: int | None = None
    video_device_id: str = ""
    audio_index: int | None = None
    video_device_name: str = "OBSBOT Tiny SE StreamCamera"
    audio_device_name: str = "OBSBOT Tiny SE Microphone"
    usb_bus: int | None = None
    usb_address: int | None = None
    usb_serial: str = ""
    quality: str = DEFAULT_QUALITY
    mjpeg_quality: int = 4
    home_ptz: dict[str, Any] | None = None

    def quality_spec(self) -> dict[str, Any]:
        return QUALITY_PRESETS.get(self.quality, QUALITY_PRESETS[DEFAULT_QUALITY])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ConsoleConfig:
    listen_host: str = "127.0.0.1"
    listen_port: int = 8766
    vid: int = OBSBOT_VID
    pid: int = 0xFEFF
    video_device_name: str = "OBSBOT Tiny SE StreamCamera"
    audio_device_name: str = "OBSBOT Tiny SE Microphone"
    quality: str = DEFAULT_QUALITY
    mjpeg_quality: int = 4
    idle_stop_sec: int = 20
    ffmpeg_bin: str = ""
    libusb_path: str = ""
    captures_dir: str = str(DEFAULT_CAPTURES_DIR)
    recordings_dir: str = str(DEFAULT_RECORDINGS_DIR)
    view_mode: str = "split"
    cameras: list[CameraSlotConfig] = field(default_factory=list)

    def resolved_ffmpeg(self) -> str:
        return self.ffmpeg_bin or find_ffmpeg()

    def resolved_libusb(self) -> str | None:
        return self.libusb_path or find_libusb()

    def quality_spec(self) -> dict[str, Any]:
        return QUALITY_PRESETS.get(self.quality, QUALITY_PRESETS[DEFAULT_QUALITY])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> ConsoleConfig:
    cfg = ConsoleConfig()
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if k == "cameras" and isinstance(v, list):
                        slots: list[CameraSlotConfig] = []
                        for idx, item in enumerate(v):
                            if not isinstance(item, dict):
                                continue
                            slot = CameraSlotConfig(id=f"cam{idx + 1}", label=f"CAM {idx + 1}")
                            for sk, sv in item.items():
                                if hasattr(slot, sk):
                                    setattr(slot, sk, sv)
                            slots.append(slot)
                        cfg.cameras = slots
                    elif hasattr(cfg, k) and v is not None:
                        setattr(cfg, k, v)
        except Exception:
            pass

    if os.environ.get("OBSBOT_LISTEN_HOST"):
        cfg.listen_host = os.environ["OBSBOT_LISTEN_HOST"]
    if os.environ.get("OBSBOT_PORT"):
        cfg.listen_port = int(os.environ["OBSBOT_PORT"])
    if os.environ.get("OBSBOT_QUALITY") in QUALITY_PRESETS:
        cfg.quality = os.environ["OBSBOT_QUALITY"]
    if os.environ.get("OBSBOT_MJPEG_QUALITY"):
        cfg.mjpeg_quality = max(1, min(15, int(os.environ["OBSBOT_MJPEG_QUALITY"])))
    if os.environ.get("OBSBOT_FFMPEG"):
        cfg.ffmpeg_bin = os.environ["OBSBOT_FFMPEG"]
    if os.environ.get("OBSBOT_LIBUSB"):
        cfg.libusb_path = os.environ["OBSBOT_LIBUSB"]
    return cfg


def save_config(cfg: ConsoleConfig, path: Path = DEFAULT_CONFIG_PATH) -> None:
    payload = json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False) + "\n"
    with _FILE_LOCK:
        tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(payload, encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(path)


def load_presets(path: Path = DEFAULT_PRESETS_PATH) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_presets(presets: dict[str, dict[str, Any]], path: Path = DEFAULT_PRESETS_PATH) -> None:
    payload = json.dumps(presets, indent=2, ensure_ascii=False) + "\n"
    with _FILE_LOCK:
        tmp = path.parent / f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)
