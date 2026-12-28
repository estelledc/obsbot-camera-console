"""Cross-platform camera/audio device discovery, ffmpeg input args, and OS helpers (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

_DEVICES_CACHE_LOCK = threading.Lock()
_DEVICES_CACHE: tuple[float, str, dict[str, Any]] | None = None
_DEVICES_CACHE_TTL = 3.0


def detect_capture_backend(platform_name: str | None = None) -> str:
    """Return the ffmpeg capture backend name for the given platform."""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("darwin"):
        return "avfoundation"
    if plat.startswith("win"):
        return "dshow"
    return "v4l2"


def parse_avfoundation_output(stderr_text: str) -> dict[str, list[dict[str, Any]]]:
    video: list[dict[str, Any]] = []
    audio: list[dict[str, Any]] = []
    section: str | None = None
    for line in stderr_text.splitlines():
        if "AVFoundation video devices:" in line:
            section = "video"
            continue
        if "AVFoundation audio devices:" in line:
            section = "audio"
            continue
        m = re.search(r"\[(\d+)\]\s+(.+)$", line)
        if m and section:
            idx = int(m.group(1))
            item = {"index": idx, "name": m.group(2).strip(), "device_id": str(idx)}
            (video if section == "video" else audio).append(item)
    return {"video": video, "audio": audio}


def parse_dshow_output(stderr_text: str) -> dict[str, list[dict[str, Any]]]:
    """Parse `ffmpeg -list_devices true -f dshow -i dummy` output."""
    video: list[dict[str, Any]] = []
    audio: list[dict[str, Any]] = []
    section: str | None = None
    for line in stderr_text.splitlines():
        if "DirectShow video devices" in line:
            section = "video"
            continue
        if "DirectShow audio devices" in line:
            section = "audio"
            continue
        if "Alternative name" in line:
            continue
        # Modern ffmpeg format: [dshow @ ...] "Device Name" (video)
        m_typed = re.search(r'"([^"]+)"\s+\((video|audio)\)', line)
        if m_typed:
            name, kind = m_typed.group(1).strip(), m_typed.group(2)
            target = video if kind == "video" else audio
            target.append({"index": len(target), "name": name, "device_id": name})
            continue
        # Legacy ffmpeg format under section header: [dshow @ ...]  "Device Name"
        if section:
            m_plain = re.search(r'"([^"]+)"', line)
            if m_plain:
                name = m_plain.group(1).strip()
                target = video if section == "video" else audio
                target.append({"index": len(target), "name": name, "device_id": name})
    return {"video": video, "audio": audio}


def parse_arecord_output(stdout_text: str) -> list[dict[str, Any]]:
    """Parse `arecord -l` output into audio device entries for Linux ALSA."""
    audio: list[dict[str, Any]] = []
    for line in stdout_text.splitlines():
        m = re.match(r"^card\s+(\d+):\s*[^[]+\[([^\]]+)\],\s*device\s+(\d+):\s*[^[]+\[([^\]]+)\]", line.strip())
        if m:
            card, card_name, dev, dev_name = m.group(1), m.group(2).strip(), m.group(3), m.group(4).strip()
            audio.append({
                "index": len(audio),
                "name": f"{card_name} ({dev_name})",
                "device_id": f"hw:{card},{dev}",
            })
    return audio


def _read_linux_v4l2_usb_bus_addr(node: Path) -> tuple[int | None, int | None]:
    """Read USB busnum/devnum for a Linux /sys/class/video4linux/videoN node."""
    try:
        dev_path = (node / "device").resolve()
        for parent in (dev_path, *dev_path.parents):
            bus_f = parent / "busnum"
            dev_f = parent / "devnum"
            if bus_f.exists() and dev_f.exists():
                return int(bus_f.read_text().strip()), int(dev_f.read_text().strip())
    except Exception:
        pass
    return None, None


def _list_v4l2_devices() -> dict[str, list[dict[str, Any]]]:
    video: list[dict[str, Any]] = []
    sys_v4l = Path("/sys/class/video4linux")
    if sys_v4l.exists():
        nodes = sorted(
            sys_v4l.glob("video*"),
            key=lambda p: int(re.sub(r"\D", "", p.name) or 0),
        )
        for node in nodes:
            idx = int(re.sub(r"\D", "", node.name) or len(video))
            name_file = node / "name"
            name = name_file.read_text(encoding="utf-8", errors="replace").strip() if name_file.exists() else node.name
            entry: dict[str, Any] = {"index": idx, "name": name, "device_id": f"/dev/{node.name}"}
            bus, addr = _read_linux_v4l2_usb_bus_addr(node)
            if bus is not None:
                entry["usb_bus"] = bus
            if addr is not None:
                entry["usb_address"] = addr
            video.append(entry)
    else:
        for dev in sorted(Path("/dev").glob("video*")):
            idx = int(re.sub(r"\D", "", dev.name) or len(video))
            video.append({"index": idx, "name": dev.name, "device_id": str(dev)})

    audio: list[dict[str, Any]] = []
    if shutil.which("arecord"):
        try:
            proc = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=5)
            audio = parse_arecord_output(proc.stdout)
        except Exception:
            pass
    if not audio:
        audio = [{"index": 0, "name": "default", "device_id": "default"}]
    return {"video": video, "audio": audio}


def parse_macos_camera_usb_info(json_text: str) -> list[dict[str, Any]]:
    """Parse `system_profiler SPCameraDataType -json` and extract USB bus from UVC Unique ID."""
    try:
        data = json.loads(json_text)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for item in data.get("SPCameraDataType", []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("_name") or "").strip()
        uid = str(item.get("spcamera_unique-id") or "").strip()
        usb_bus: int | None = None
        # macOS UVC Unique ID format: 0x<locationID><vid4><pid4>, where locationID >> 24 == libusb bus number
        m = re.fullmatch(r"0x([0-9a-fA-F]+)([0-9a-fA-F]{4})([0-9a-fA-F]{4})", uid)
        if m:
            loc_id = int(m.group(1), 16)
            usb_bus = (loc_id >> 24) & 0xFF
        out.append({"name": name, "unique_id": uid, "usb_bus": usb_bus})
    return out


def _enrich_avfoundation_with_usb_bus(video_devices: list[dict[str, Any]]) -> None:
    """Attach hardware-verified `usb_bus` and `unique_id` onto macOS AVFoundation video devices."""
    if not sys.platform.startswith("darwin") or not video_devices:
        return
    try:
        proc = subprocess.run(
            ["system_profiler", "SPCameraDataType", "-json"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return
        sp_cams = parse_macos_camera_usb_info(proc.stdout)
    except Exception:
        return

    by_name: dict[str, list[dict[str, Any]]] = {}
    for c in sp_cams:
        by_name.setdefault(c["name"], []).append(c)

    seen_counts: dict[str, int] = {}
    for vd in video_devices:
        name = vd["name"]
        occ = seen_counts.get(name, 0)
        seen_counts[name] = occ + 1
        matches = by_name.get(name)
        if matches and occ < len(matches):
            if matches[occ]["usb_bus"] is not None:
                vd["usb_bus"] = matches[occ]["usb_bus"]
            if matches[occ]["unique_id"]:
                vd["unique_id"] = matches[occ]["unique_id"]
                # Use macOS CoreMediaIO uniqueID as device_id so ffmpeg always opens the exact physical camera
                vd["device_id"] = matches[occ]["unique_id"]


def list_capture_devices(ffmpeg_bin: str, backend: str | None = None, force: bool = False) -> dict[str, Any]:
    """List video and audio capture devices using the active OS backend (short TTL cache)."""
    global _DEVICES_CACHE
    be = backend or detect_capture_backend()
    now = time.monotonic()
    if not force:
        with _DEVICES_CACHE_LOCK:
            if _DEVICES_CACHE and _DEVICES_CACHE[1] == be and (now - _DEVICES_CACHE[0]) < _DEVICES_CACHE_TTL:
                cached = _DEVICES_CACHE[2]
                return {
                    "backend": cached["backend"],
                    "video": [dict(d) for d in cached["video"]],
                    "audio": [dict(d) for d in cached["audio"]],
                }
    if be == "avfoundation":
        proc = subprocess.run(
            [ffmpeg_bin, "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True,
            text=True,
            timeout=5,
        )
        parsed = parse_avfoundation_output(proc.stderr)
        _enrich_avfoundation_with_usb_bus(parsed["video"])
        res = {"backend": be, "video": parsed["video"], "audio": parsed["audio"]}
    elif be == "dshow":
        proc = subprocess.run(
            [ffmpeg_bin, "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        parsed = parse_dshow_output(proc.stderr)
        res = {"backend": be, "video": parsed["video"], "audio": parsed["audio"]}
    else:
        parsed = _list_v4l2_devices()
        res = {"backend": "v4l2", "video": parsed["video"], "audio": parsed["audio"]}
    with _DEVICES_CACHE_LOCK:
        _DEVICES_CACHE = (time.monotonic(), be, res)
    return {
        "backend": res["backend"],
        "video": [dict(d) for d in res["video"]],
        "audio": [dict(d) for d in res["audio"]],
    }


def resolve_device(
    devices: list[dict[str, Any]],
    preferred_name: str,
    fallback_substr: str = "OBSBOT",
    preferred_index: int | None = None,
    occurrence: int = 0,
    preferred_device_id: str | None = None,
    strict_device_id: bool = False,
) -> dict[str, Any] | None:
    if preferred_device_id:
        for d in devices:
            if str(d.get("device_id") or "") == preferred_device_id or str(d.get("unique_id") or "") == preferred_device_id:
                return d
        if strict_device_id:
            return None
    if preferred_index is not None:
        for d in devices:
            if d["index"] == preferred_index:
                return d
    exact = [d for d in devices if d["name"] == preferred_name]
    if exact:
        return exact[occurrence] if occurrence < len(exact) else exact[0]
    sub = [d for d in devices if fallback_substr.lower() in d["name"].lower()]
    if sub:
        return sub[occurrence] if occurrence < len(sub) else sub[0]
    return None


def ensure_macos_capture_helper() -> str | None:
    """Compile (if needed) and return path to the native macOS AVFoundation uniqueID capture binary."""
    if not sys.platform.startswith("darwin"):
        return None
    pkg_dir = Path(__file__).resolve().parent
    src = pkg_dir / "macos_capture.swift"
    bin_path = pkg_dir / "_macos_capture"
    if not src.exists():
        return None
    if bin_path.exists() and bin_path.stat().st_mtime >= src.stat().st_mtime:
        return str(bin_path)
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    try:
        proc = subprocess.run(
            [
                swiftc, "-O",
                "-framework", "AVFoundation",
                "-framework", "CoreImage",
                "-framework", "CoreMedia",
                "-framework", "CoreVideo",
                str(src), "-o", str(bin_path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode == 0 and bin_path.exists():
            return str(bin_path)
    except Exception:
        pass
    return None


def build_ffmpeg_input_args(
    backend: str,
    video_dev: dict[str, Any],
    audio_dev: dict[str, Any] | None,
    width: int,
    height: int,
    fps: int,
) -> list[str]:
    """Build platform-specific ffmpeg input arguments for preview or recording."""
    # Note: ffmpeg avfoundation parses input with atoi(), so always pass numeric index (never hex uniqueID).
    v_id = str(video_dev["index"]) if backend == "avfoundation" else str(video_dev.get("device_id", video_dev["index"]))
    a_id = str(audio_dev["index"]) if (audio_dev is not None and backend == "avfoundation") else (
        str(audio_dev.get("device_id", audio_dev["index"])) if audio_dev is not None else None
    )

    if backend == "avfoundation":
        inp = f"{v_id}:{a_id}" if a_id is not None else f"{v_id}:none"
        return [
            "-f", "avfoundation",
            "-pixel_format", "nv12",
            "-framerate", str(fps),
            "-video_size", f"{width}x{height}",
            "-i", inp,
        ]

    if backend == "dshow":
        v_name = str(video_dev.get("device_id") or video_dev["name"])
        if audio_dev is not None:
            a_name = str(audio_dev.get("device_id") or audio_dev["name"])
            inp = f"video={v_name}:audio={a_name}"
        else:
            inp = f"video={v_name}"
        return [
            "-f", "dshow",
            "-framerate", str(fps),
            "-video_size", f"{width}x{height}",
            "-i", inp,
        ]

    # Linux v4l2 + optional ALSA/PulseAudio
    args = [
        "-f", "v4l2",
        "-framerate", str(fps),
        "-video_size", f"{width}x{height}",
        "-i", v_id,
    ]
    if a_id is not None:
        audio_fmt = "pulse" if a_id == "pulse" else "alsa"
        args += ["-f", audio_fmt, "-i", a_id]
    return args


def open_folder_in_file_manager(path: Path) -> None:
    """Open a local directory in the OS file manager (Finder / xdg-open / Explorer)."""
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("darwin"):
        subprocess.Popen(["open", str(path)])
    elif sys.platform.startswith("win"):
        if hasattr(os, "startfile"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["explorer", str(path)])
    else:
        opener = shutil.which("xdg-open") or "xdg-open"
        subprocess.Popen([opener, str(path)])
