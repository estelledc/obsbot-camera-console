"""Threaded local HTTP server and REST API for OBSBOT Camera Console."""

from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import mimetypes
import os
import re
import select
import signal
import socket
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    QUALITY_PRESETS,
    CameraSlotConfig,
    ConsoleConfig,
    load_config,
    load_presets,
    save_config,
    save_presets,
)
from .media import MediaManager, record_for
from .recording import RecordingClock
from .platform_media import detect_capture_backend, list_capture_devices, open_folder_in_file_manager
from .uvc import OBSBOTUVCController, UVCError, enumerate_obsbot_usb_devices
from .worker import StreamMjpegWorker
from .xu import OBSBOTVendorController


def _probe_usb_serial(cfg: ConsoleConfig, ud: dict[str, Any]) -> str:
    """Best-effort read of an OBSBOT camera's hardware serial number over XU2."""
    uvc = OBSBOTUVCController(
        vid=int(ud.get("vid", cfg.vid)),
        pid=int(ud.get("pid", cfg.pid)),
        libusb_path=cfg.resolved_libusb(),
        usb_bus=int(ud["usb_bus"]),
        usb_address=int(ud["usb_address"]),
        strict_usb_binding=True,
    )
    try:
        xu = OBSBOTVendorController(uvc)
        return str(xu.get_system_info().get("serial") or "").strip()
    except Exception:
        return ""
    finally:
        uvc.close()


def discover_camera_slots(
    cfg: ConsoleConfig,
    force: bool = False,
    known_serials: dict[tuple[int, int], str] | None = None,
) -> list[CameraSlotConfig]:
    """Merge saved camera slots with live capture and USB devices (pure: never mutates cfg.cameras in place)."""
    try:
        cap_devs = list_capture_devices(cfg.resolved_ffmpeg(), force=force)
    except Exception:
        cap_devs = {"backend": detect_capture_backend(), "video": [], "audio": []}
    try:
        usb_devs = enumerate_obsbot_usb_devices(cfg.resolved_libusb(), cfg.vid)
    except Exception:
        usb_devs = []

    obsbot_videos = [d for d in cap_devs.get("video", []) if "obsbot" in d["name"].lower()]
    obsbot_audios = [d for d in cap_devs.get("audio", []) if "obsbot" in d["name"].lower()]
    valid_video_by_idx = {d["index"]: d for d in cap_devs.get("video", [])}
    valid_video_by_id = {str(d.get("device_id") or ""): d for d in cap_devs.get("video", []) if d.get("device_id")}
    valid_video_indices = set(valid_video_by_idx.keys())
    valid_audio_by_idx = {d["index"]: d for d in cap_devs.get("audio", [])}
    valid_audio_indices = set(valid_audio_by_idx.keys())
    valid_usb_pairs = {(d["usb_bus"], d["usb_address"]) for d in usb_devs}
    usb_by_bus: dict[int, list[dict[str, Any]]] = {}
    for d in usb_devs:
        usb_by_bus.setdefault(d["usb_bus"], []).append(d)

    count = max(len(obsbot_videos), len(usb_devs), len(cfg.cameras), 1)
    used_usb: set[tuple[int, int]] = set()
    used_vidx: set[int] = set()
    used_aidx: set[int] = set()

    # Always clone existing slots so callers (e.g. reconcile_cameras) can accurately diff old vs new state
    raw_slots: list[CameraSlotConfig] = []
    for i in range(count):
        if i < len(cfg.cameras):
            slot = copy.deepcopy(cfg.cameras[i])
            if not slot.id:
                slot.id = f"cam{i + 1}"
            if not slot.label:
                slot.label = f"CAM {i + 1}"
        else:
            slot = CameraSlotConfig(
                id=f"cam{i + 1}",
                label=f"CAM {i + 1}",
                vid=cfg.vid,
                pid=cfg.pid,
                video_device_name=cfg.video_device_name,
                audio_device_name=cfg.audio_device_name,
                quality=cfg.quality,
                mjpeg_quality=4,
            )
        raw_slots.append(slot)

    # Pass 1: Hardware serial identity pinning (survives USB port swaps & hot-plug without swapping cam1/cam2)
    saved_serials = {s.usb_serial for s in raw_slots if s.usb_serial}
    usb_by_serial: dict[str, dict[str, Any]] = {}
    if saved_serials and usb_devs:
        cached_map = dict(known_serials or {})
        for s in raw_slots:
            if s.usb_serial and s.usb_bus is not None and s.usb_address is not None:
                cached_map.setdefault((s.usb_bus, s.usb_address), s.usb_serial)
        for ud in usb_devs:
            pair = (ud["usb_bus"], ud["usb_address"])
            sn = "" if force else cached_map.get(pair, "")
            if not sn:
                sn = _probe_usb_serial(cfg, ud)
            if sn:
                usb_by_serial[sn] = ud
    all_serials_probed = bool(saved_serials) and (len(usb_by_serial) == len(usb_devs))

    pinned_slots: set[int] = set()
    if usb_by_serial or (all_serials_probed and len(usb_devs) == 0):
        for idx, slot in enumerate(raw_slots):
            if not slot.usb_serial:
                continue
            ud = usb_by_serial.get(slot.usb_serial)
            if ud is not None:
                pair = (ud["usb_bus"], ud["usb_address"])
                if pair not in used_usb:
                    slot.usb_bus = ud["usb_bus"]
                    slot.usb_address = ud["usb_address"]
                    slot.pid = ud["pid"]
                    used_usb.add(pair)
                    pinned_slots.add(idx)
                    # Bind the video device on this exact USB bus (prefer existing device_id if still on same bus)
                    matched_vdev = None
                    if slot.video_device_id and slot.video_device_id in valid_video_by_id:
                        cand = valid_video_by_id[slot.video_device_id]
                        if cand["index"] not in used_vidx and cand.get("usb_bus") == slot.usb_bus:
                            matched_vdev = cand
                    if matched_vdev is None:
                        for vd in obsbot_videos:
                            if vd["index"] not in used_vidx and vd.get("usb_bus") == slot.usb_bus:
                                matched_vdev = vd
                                break
                    if matched_vdev is not None:
                        slot.video_index = matched_vdev["index"]
                        slot.video_device_name = matched_vdev["name"]
                        slot.video_device_id = str(matched_vdev.get("device_id") or "")
                        used_vidx.add(matched_vdev["index"])
                    else:
                        slot.video_index = None
                        slot.video_device_id = ""
            elif all_serials_probed:
                # This camera's serial is definitely absent from all live USB devices -> mark unplugged cleanly
                slot.usb_bus = None
                slot.usb_address = None
                slot.video_index = None
                slot.video_device_id = ""
                pinned_slots.add(idx)

    slots: list[CameraSlotConfig] = []
    for i, slot in enumerate(raw_slots):
        if i not in pinned_slots:
            # Prefer stable hardware device_id (macOS uniqueID / Linux /dev/videoN) over shifting index
            cur_vdev = None
            if slot.video_device_id and slot.video_device_id in valid_video_by_id:
                cand_vdev = valid_video_by_id[slot.video_device_id]
                if cand_vdev["index"] not in used_vidx:
                    cur_vdev = cand_vdev
                    slot.video_index = cand_vdev["index"]
            if cur_vdev is None and slot.video_index is not None:
                cur_vdev = valid_video_by_idx.get(slot.video_index)
            cur_vname = cur_vdev["name"] if cur_vdev else ""
            stale_non_obsbot = ("obsbot" not in cur_vname.lower()) and any(
                vd["index"] not in used_vidx for vd in obsbot_videos
            )
            if slot.video_index not in valid_video_indices or slot.video_index in used_vidx or stale_non_obsbot:
                slot.video_index = None
                slot.video_device_id = ""
                cur_vdev = None
                for vd in obsbot_videos:
                    if vd["index"] not in used_vidx:
                        slot.video_index = vd["index"]
                        slot.video_device_name = vd["name"]
                        slot.video_device_id = str(vd.get("device_id") or "")
                        cur_vdev = vd
                        break
            elif cur_vdev is not None:
                slot.video_device_id = str(cur_vdev.get("device_id") or "")
            if slot.video_index is not None:
                used_vidx.add(slot.video_index)

            # Prefer hardware-verified USB bus from the matched video device (supports multiple cameras on same hub/bus)
            hw_bus = cur_vdev.get("usb_bus") if cur_vdev else None
            if hw_bus is not None and hw_bus in usb_by_bus:
                for ud in usb_by_bus[hw_bus]:
                    cand = (ud["usb_bus"], ud["usb_address"])
                    if cand not in used_usb:
                        slot.usb_bus = ud["usb_bus"]
                        slot.usb_address = ud["usb_address"]
                        slot.pid = ud["pid"]
                        break

            pair = (slot.usb_bus, slot.usb_address)
            if (
                slot.usb_bus is None
                or slot.usb_address is None
                or pair not in valid_usb_pairs
                or pair in used_usb
            ):
                slot.usb_bus = None
                slot.usb_address = None
                for ud in usb_devs:
                    cand = (ud["usb_bus"], ud["usb_address"])
                    if cand not in used_usb:
                        slot.usb_bus = ud["usb_bus"]
                        slot.usb_address = ud["usb_address"]
                        slot.pid = ud["pid"]
                        break
            if slot.usb_bus is not None and slot.usb_address is not None:
                used_usb.add((slot.usb_bus, slot.usb_address))

        # Always auto-select an OBSBOT microphone (never leave muted/-1 or stuck on iPhone/non-OBSBOT mic)
        cur_adev = valid_audio_by_idx.get(slot.audio_index) if slot.audio_index is not None else None
        cur_aname = cur_adev["name"] if cur_adev else ""
        stale_non_obsbot_audio = ("obsbot" not in cur_aname.lower()) and any(
            ad["index"] not in used_aidx for ad in obsbot_audios
        )
        if (
            slot.audio_index is None
            or slot.audio_index < 0
            or slot.audio_index not in valid_audio_indices
            or slot.audio_index in used_aidx
            or stale_non_obsbot_audio
        ):
            slot.audio_index = None
            for ad in obsbot_audios:
                if ad["index"] not in used_aidx:
                    slot.audio_index = ad["index"]
                    slot.audio_device_name = ad["name"]
                    break
            if slot.audio_index is None and obsbot_audios:
                slot.audio_index = obsbot_audios[0]["index"]
                slot.audio_device_name = obsbot_audios[0]["name"]
            elif slot.audio_index is None and cap_devs.get("audio"):
                first_a = cap_devs["audio"][0]
                slot.audio_index = first_a["index"]
                slot.audio_device_name = first_a["name"]
        if slot.audio_index is not None and slot.audio_index >= 0:
            used_aidx.add(slot.audio_index)

        slots.append(slot)
    return slots


LOGGER = logging.getLogger("obsbot_console")


def _setup_logging() -> None:
    if LOGGER.handlers:
        return
    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    log_path = PROJECT_ROOT / "server.log"
    try:
        fh = RotatingFileHandler(str(log_path), maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8")
        fh.setFormatter(fmt)
        LOGGER.addHandler(fh)
    except Exception:
        pass
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    LOGGER.addHandler(sh)


class CameraUnit:
    """Encapsulates all controllers and stream/recording workers for one camera."""

    def __init__(self, cfg: ConsoleConfig, slot: CameraSlotConfig, occurrence: int = 0):
        self.cfg = cfg
        self.slot = slot
        self.occurrence = occurrence
        self.uvc = OBSBOTUVCController(
            vid=slot.vid,
            pid=slot.pid,
            libusb_path=cfg.resolved_libusb(),
            usb_bus=slot.usb_bus,
            usb_address=slot.usb_address,
            strict_usb_binding=True,
        )
        self.xu = OBSBOTVendorController(self.uvc)
        self.worker = StreamMjpegWorker(cfg, slot=slot, occurrence=occurrence)
        self.media = MediaManager(cfg, self.worker, slot=slot, occurrence=occurrence)
        self._identify_lock = threading.Lock()

    def identify_blink(self) -> dict[str, Any]:
        if not self._identify_lock.acquire(blocking=False):
            return {"camera_id": self.slot.id, "busy": True}
        try:
            cur_status = self.xu.get_status()
            orig_light = int(cur_status.get("status_light", 3))
            restore = orig_light if orig_light > 0 else 3
            for lv in (0, 3, 0, 3):
                self.xu.set_status_light(lv)
                time.sleep(0.18)
            self.xu.set_status_light(restore)
            return {"camera_id": self.slot.id, "restored_light": restore, "busy": False}
        finally:
            self._identify_lock.release()

    def status_dict(self) -> dict[str, Any]:
        info = self.uvc.probe_device_info()
        if info.get("connected"):
            qs = self.xu.get_quick_status()
            info["sleeping"] = qs["sleeping"]
            info["ai_mode"] = qs["ai_mode"]
        else:
            info["sleeping"] = None
            info["ai_mode"] = None
        if info.get("connected") and not self.slot.usb_serial:
            try:
                sn = self.xu.get_system_info().get("serial") or ""
                if sn:
                    self.slot.usb_serial = sn
            except Exception:
                pass
        info["serial"] = self.slot.usb_serial or None
        return {
            "id": self.slot.id,
            "label": self.slot.label,
            "slot": self.slot.to_dict(),
            "device": info,
            "stream": self.worker.status(),
            "recording": self.media.recording_status(),
        }

    def shutdown(self) -> None:
        self.media.stop_recording()
        self.worker.stop()
        self.uvc.close()


class ConsoleState:
    def __init__(self, cfg: ConsoleConfig):
        self.cfg = cfg
        self.boot_id = f"{os.getpid()}-{int(time.time() * 1000)}"
        self.camera_order: list[str] = []
        self.cameras: dict[str, CameraUnit] = {}
        self.shutting_down = False
        self._shutdown_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._status_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="obsbot-status")
        self._last_usb_sig: tuple[tuple[int, int, int, int], ...] = ()
        self._init_cameras()
        self._start_hotplug_monitor()

    def _usb_signature(self) -> tuple[tuple[int, int, int, int], ...]:
        try:
            devs = enumerate_obsbot_usb_devices(self.cfg.resolved_libusb(), self.cfg.vid)
            return tuple((d["vid"], d["pid"], d["usb_bus"], d["usb_address"]) for d in devs)
        except Exception:
            return ()

    def _has_pending_video_bind(self) -> bool:
        with self._state_lock:
            for cam in self.cameras.values():
                s = cam.slot
                if s.usb_bus is not None and s.usb_bus != -1 and s.video_index is None:
                    return True
        return False

    def _start_hotplug_monitor(self) -> None:
        self._last_usb_sig = self._usb_signature()

        def _monitor() -> None:
            pending_video_retries = 0
            while not self.shutting_down:
                time.sleep(0.4)
                if self.shutting_down:
                    break
                sig = self._usb_signature()
                if sig != self._last_usb_sig:
                    LOGGER.info("USB hot-plug change detected: %s -> %s", self._last_usb_sig, sig)
                    self._last_usb_sig = sig
                    # Brief settle wait for OS video registration; follow-up retries catch slower CoreMediaIO attach
                    time.sleep(0.35)
                    if not self.shutting_down:
                        try:
                            self.reconcile_cameras()
                        except Exception as exc:
                            LOGGER.warning("Hot-plug reconcile failed: %s", exc)
                        pending_video_retries = 12 if self._has_pending_video_bind() else 0
                elif pending_video_retries > 0:
                    # Fast retry (every 0.4s) while macOS CoreMediaIO finishes registering UVC video stream
                    pending_video_retries -= 1
                    try:
                        self.reconcile_cameras()
                    except Exception as exc:
                        LOGGER.warning("Delayed hot-plug video reconcile failed: %s", exc)
                    if not self._has_pending_video_bind():
                        pending_video_retries = 0

        threading.Thread(target=_monitor, name="obsbot-hotplug-monitor", daemon=True).start()

    def reconcile_cameras(self) -> list[dict[str, Any]]:
        """Re-scan capture & USB devices and hot-bind newly plugged or moved cameras without restart."""
        with self._state_lock:
            # Snapshot current bindings BEFORE discovery so we can accurately detect changes
            prev_snap: dict[str, tuple[Any, ...]] = {
                cid: (
                    c.slot.usb_bus,
                    c.slot.usb_address,
                    c.slot.video_index,
                    c.slot.video_device_id,
                    c.slot.audio_index,
                    c.uvc.usb_bus,
                    c.uvc.usb_address,
                )
                for cid, c in self.cameras.items()
            }
            new_slots = discover_camera_slots(self.cfg, force=True)
            self._last_usb_sig = self._usb_signature()
            changed_any = False
            for idx, slot in enumerate(new_slots):
                existing = self.cameras.get(slot.id)
                if existing is None:
                    self.cameras[slot.id] = CameraUnit(self.cfg, slot, occurrence=idx)
                    if slot.id not in self.camera_order:
                        self.camera_order.append(slot.id)
                    changed_any = True
                    LOGGER.info(
                        "Hot-added camera %s: video=%s dev_id=%s usb=%s:%s",
                        slot.id, slot.video_index, slot.video_device_id, slot.usb_bus, slot.usb_address,
                    )
                else:
                    old_bus, old_addr, old_vidx, old_vid, old_aidx, uvc_bus, uvc_addr = prev_snap[slot.id]
                    usb_changed = (
                        old_bus != slot.usb_bus
                        or old_addr != slot.usb_address
                        or uvc_bus != slot.usb_bus
                        or uvc_addr != slot.usb_address
                    )
                    vid_changed = (
                        (old_vid != slot.video_device_id)
                        if (old_vid and slot.video_device_id)
                        else (old_vidx != slot.video_index or old_vid != slot.video_device_id)
                    )
                    if usb_changed or vid_changed or old_aidx != slot.audio_index:
                        changed_any = True
                        LOGGER.info(
                            "Hot-reconciled camera %s: usb %s:%s -> %s:%s, video %s(%s) -> %s(%s)",
                            slot.id, old_bus, old_addr, slot.usb_bus, slot.usb_address,
                            old_vidx, old_vid, slot.video_index, slot.video_device_id,
                        )
                    existing.slot = slot
                    existing.worker.slot = slot
                    existing.media.slot = slot
                    if usb_changed:
                        # Preserve saved usb_serial so unplug/replug remembers camera identity
                        existing.uvc.rebind_usb(slot.usb_bus, slot.usb_address)
                        existing.xu.invalidate_cache()
                        if slot.usb_bus is None and existing.media.recording_status().get("recording"):
                            try:
                                existing.media.stop_recording()
                            except Exception:
                                pass
                    st_w = existing.worker.status()
                    if slot.video_index is None and not slot.video_device_id:
                        if st_w["running"]:
                            existing.worker.stop()
                    elif (vid_changed or usb_changed) and slot.video_index is not None:
                        # Pre-warm capture immediately on hot-plug even before browser's next poll attaches
                        existing.worker._force_ffmpeg_fallback = False
                        existing.worker._force_device_rescan = True
                        if st_w["running"] or st_w["restarting"]:
                            existing.worker.restart()
                        else:
                            existing.worker.start()
                    elif not st_w["running"] and st_w["subscribers"] > 0 and slot.video_index is not None:
                        existing.worker._force_ffmpeg_fallback = False
                        existing.worker._force_device_rescan = True
                        existing.worker.start()
            self.cfg.cameras = [self.cameras[cid].slot for cid in self.camera_order if cid in self.cameras]
            if changed_any and DEFAULT_CONFIG_PATH.exists():
                try:
                    save_config(self.cfg)
                except Exception:
                    pass
            return [c.status_dict() for c in self.ordered_cameras()]

    def _init_cameras(self) -> None:
        prev_pairs = [(s.id, s.video_index, s.video_device_id, s.audio_index, s.usb_bus, s.usb_address) for s in self.cfg.cameras]
        slots = discover_camera_slots(self.cfg)
        self.camera_order = [s.id for s in slots]
        self.cameras = {s.id: CameraUnit(self.cfg, s, occurrence=idx) for idx, s in enumerate(slots)}
        self.cfg.cameras = slots
        new_pairs = [(s.id, s.video_index, s.video_device_id, s.audio_index, s.usb_bus, s.usb_address) for s in slots]
        if DEFAULT_CONFIG_PATH.exists() and prev_pairs and prev_pairs != new_pairs:
            try:
                save_config(self.cfg)
            except Exception:
                pass

    def sync_usb_from_hardware(self) -> list[dict[str, Any]]:
        devs = list_capture_devices(self.cfg.resolved_ffmpeg())
        usb_devs = enumerate_obsbot_usb_devices(self.cfg.resolved_libusb(), self.cfg.vid)
        v_by_idx = {d["index"]: d for d in devs.get("video", [])}
        usb_by_bus: dict[int, list[dict[str, Any]]] = {}
        for u in usb_devs:
            usb_by_bus.setdefault(u["usb_bus"], []).append(u)
        used_usb: set[tuple[int, int]] = set()
        for cam in self.ordered_cameras():
            vdev = v_by_idx.get(cam.slot.video_index) if cam.slot.video_index is not None else None
            hw_bus = vdev.get("usb_bus") if vdev else None
            if hw_bus is not None and hw_bus in usb_by_bus:
                ud = next((u for u in usb_by_bus[hw_bus] if (u["usb_bus"], u["usb_address"]) not in used_usb), None)
                if ud is not None:
                    used_usb.add((ud["usb_bus"], ud["usb_address"]))
                    if cam.slot.usb_bus != ud["usb_bus"] or cam.slot.usb_address != ud["usb_address"]:
                        cam.slot.usb_bus = ud["usb_bus"]
                        cam.slot.usb_address = ud["usb_address"]
                        cam.slot.usb_serial = ""
                        cam.uvc.rebind_usb(ud["usb_bus"], ud["usb_address"])
                        cam.xu.invalidate_cache()
        save_config(self.cfg)
        return [c.status_dict() for c in self.ordered_cameras()]

    def get_camera(self, cam_id: str | None = None) -> CameraUnit:
        if cam_id:
            if cam_id not in self.cameras:
                raise ValueError(f"Unknown camera id: {cam_id}")
            return self.cameras[cam_id]
        return self.cameras[self.camera_order[0]]

    def ordered_cameras(self) -> list[CameraUnit]:
        return [self.cameras[cid] for cid in self.camera_order if cid in self.cameras]

    def all_status_dicts(self) -> list[dict[str, Any]]:
        cams = self.ordered_cameras()
        if len(cams) <= 1:
            return [c.status_dict() for c in cams]
        futs = [self._status_pool.submit(c.status_dict) for c in cams]
        return [f.result() for f in futs]

    def swap_usb_bindings(self) -> list[dict[str, Any]]:
        cams = self.ordered_cameras()
        if len(cams) < 2:
            raise ValueError("Need at least 2 cameras to swap USB bindings")
        a, b = cams[0], cams[1]
        a_bus, a_addr = a.slot.usb_bus, a.slot.usb_address
        b_bus, b_addr = b.slot.usb_bus, b.slot.usb_address
        a.slot.usb_bus, a.slot.usb_address = b_bus, b_addr
        b.slot.usb_bus, b.slot.usb_address = a_bus, a_addr
        a.slot.usb_serial, b.slot.usb_serial = b.slot.usb_serial, a.slot.usb_serial
        a.uvc.rebind_usb(a.slot.usb_bus, a.slot.usb_address)
        b.uvc.rebind_usb(b.slot.usb_bus, b.slot.usb_address)
        a.xu.invalidate_cache()
        b.xu.invalidate_cache()
        save_config(self.cfg)
        return [c.status_dict() for c in cams]

    def swap_camera_order(self) -> list[str]:
        if len(self.camera_order) < 2:
            raise ValueError("Need at least 2 cameras to swap order")
        self.camera_order[0], self.camera_order[1] = self.camera_order[1], self.camera_order[0]
        self.cfg.cameras = [self.cameras[cid].slot for cid in self.camera_order]
        save_config(self.cfg)
        return list(self.camera_order)

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self.shutting_down:
                return
            self.shutting_down = True
        cams = self.ordered_cameras()
        threads = [threading.Thread(target=c.shutdown, name=f"obsbot-shutdown-{c.slot.id}") for c in cams]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=6.0)
        self._status_pool.shutdown(wait=False)


class ConsoleHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], state: ConsoleState):
        super().__init__(server_address, handler_cls)
        self.state = state


class ConsoleHandler(BaseHTTPRequestHandler):
    server: ConsoleHTTPServer

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        msg = format % args
        if '"GET /api/status HTTP/' in msg and '" 200 ' in msg:
            return
        LOGGER.info("[http] %s - %s", self.address_string(), msg)

    @property
    def st(self) -> ConsoleState:
        return self.server.state

    def _resolve_cam(self, query: dict[str, list[str]], body: dict[str, Any] | None = None) -> CameraUnit:
        cam_id: str | None = None
        if body:
            cam_id = body.get("cam") or body.get("camera_id")
        if not cam_id:
            vals = query.get("cam") or query.get("camera_id")
            if vals:
                cam_id = vals[0]
        return self.st.get_camera(str(cam_id) if cam_id else None)

    def _send_json(self, data: Any, status: int = 200) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1024 * 1024))
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc

    def _serve_file_with_range(self, path: Path) -> None:
        if not path.exists() or not path.is_file():
            self._send_json({"ok": False, "error": "File not found"}, 404)
            return
        size = path.stat().st_size
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), size - 1)
                if start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def _client_disconnected(self) -> bool:
        try:
            r, _, _ = select.select([self.connection], [], [], 0)
            if r:
                data = self.connection.recv(1, socket.MSG_PEEK)
                if not data:
                    return True
        except OSError:
            return True
        return False

    def _serve_mjpeg(self, cam: CameraUnit) -> None:
        # Auto-wake camera if it entered hardware sleep so preview/reconnect immediately gets frames
        try:
            if cam.xu.is_sleeping():
                cam.xu.ensure_awake()
        except Exception:
            pass
        cam.worker.subscribe()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            seq = 0
            idle_timeouts = 0
            while not self.st.shutting_down:
                next_seq, frame = cam.worker.wait_next_frame(seq, timeout=3.0)
                if self.st.shutting_down or self._client_disconnected():
                    break
                if not frame or next_seq <= seq:
                    idle_timeouts += 1
                    st = cam.worker.status()
                    # If hardware auto-slept mid-stream, wake it automatically on first timeout
                    if idle_timeouts == 2:
                        try:
                            if cam.xu.is_sleeping():
                                LOGGER.info("Camera %s auto-slept during stream; waking up...", cam.slot.id)
                                cam.xu.ensure_awake()
                        except Exception:
                            pass
                    if not st["running"] and not st.get("restarting"):
                        break
                    # Close stalled stream cleanly after ~15s without frames so zombie subscribers never pile up
                    if idle_timeouts >= 5:
                        break
                    continue
                idle_timeouts = 0
                seq = next_seq
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                )
                try:
                    self.wfile.write(header + frame + b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    break
        finally:
            cam.worker.unsubscribe()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                html_path = PROJECT_ROOT / "index.html"
                raw = html_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return

            if path == "/stream.mjpg":
                self._serve_mjpeg(self._resolve_cam(query))
                return

            m_stream = re.fullmatch(r"/stream/([A-Za-z0-9_-]+)\.mjpg", path)
            if m_stream:
                self._serve_mjpeg(self.st.get_camera(m_stream.group(1)))
                return

            if path == "/api/status":
                cams_status = self.st.all_status_dicts()
                primary = cams_status[0]
                self._send_json({
                    "ok": True,
                    "boot_id": self.st.boot_id,
                    "timed_recording": True,
                    "cameras": cams_status,
                    "view_mode": self.st.cfg.view_mode,
                    "device": primary["device"],
                    "stream": primary["stream"],
                    "recording": primary["recording"],
                    "qualities": QUALITY_PRESETS,
                    "config": {
                        "quality": primary["slot"]["quality"],
                        "mjpeg_quality": primary["slot"]["mjpeg_quality"],
                        "ffmpeg": self.st.cfg.resolved_ffmpeg(),
                        "libusb": self.st.cfg.resolved_libusb(),
                    },
                })
                return

            if path == "/api/devices":
                devs = list_capture_devices(self.st.cfg.resolved_ffmpeg())
                usb_list = enumerate_obsbot_usb_devices(self.st.cfg.resolved_libusb(), self.st.cfg.vid)
                primary = self.st.get_camera()
                self._send_json({
                    "ok": True,
                    "backend": devs.get("backend"),
                    "usb": primary.uvc.probe_device_info(),
                    "usb_devices": usb_list,
                    "capture": devs,
                    "avfoundation": devs,
                })
                return

            if path == "/api/ptz":
                cam = self._resolve_cam(query)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "ptz": cam.uvc.get_ptz()})
                return

            if path == "/api/controls":
                cam = self._resolve_cam(query)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "controls": cam.uvc.get_all_controls()})
                return

            if path == "/api/vendor/status":
                cam = self._resolve_cam(query)
                self._send_json({
                    "ok": True,
                    "camera_id": cam.slot.id,
                    "vendor": cam.xu.get_status(),
                    "hw_presets": cam.xu.list_hw_presets(),
                })
                return

            if path == "/api/hw-presets":
                cam = self._resolve_cam(query)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "hw_presets": cam.xu.list_hw_presets()})
                return

            if path == "/api/presets":
                self._send_json({"ok": True, "presets": load_presets()})
                return

            if path == "/api/captures":
                cam = self.st.get_camera()
                self._send_json({
                    "ok": True,
                    "items": cam.media.list_files(cam.media.captures_dir, ".jpg"),
                })
                return

            if path == "/api/recordings":
                cam = self._resolve_cam(query)
                self._send_json({
                    "ok": True,
                    "status": cam.media.recording_status(),
                    "statuses": {c.slot.id: c.media.recording_status() for c in self.st.ordered_cameras()},
                    "items": cam.media.list_files(cam.media.recordings_dir, ".mp4"),
                })
                return

            if path.startswith("/captures/"):
                name = urllib.parse.unquote(path[len("/captures/"):])
                if "/" in name or "\\" in name or name.startswith("."):
                    self._send_json({"ok": False, "error": "Invalid filename"}, 400)
                    return
                cam = self.st.get_camera()
                self._serve_file_with_range(cam.media.captures_dir / name)
                return

            if path.startswith("/recordings/"):
                name = urllib.parse.unquote(path[len("/recordings/"):])
                if "/" in name or "\\" in name or name.startswith("."):
                    self._send_json({"ok": False, "error": "Invalid filename"}, 400)
                    return
                cam = self.st.get_camera()
                self._serve_file_with_range(cam.media.recordings_dir / name)
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, 404)
        except (ValueError, KeyError, TypeError) as exc:
            LOGGER.warning("HTTP %s %s -> 400: %s", self.command, path, exc)
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except (UVCError, RuntimeError) as exc:
            LOGGER.warning("HTTP %s %s -> 500: %s", self.command, path, exc)
            self._send_json({"ok": False, "error": str(exc)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        try:
            body = self._read_json()

            if path == "/api/cameras/config":
                if any(k in body for k in ("quality", "mjpeg_quality", "video_index", "audio_index")):
                    if any(c.media.recording_status()["recording"] for c in self.st.ordered_cameras()):
                        raise ValueError("请先停止录像再修改设备绑定或画质")
                if body.get("view_mode") in ("split", "pip", "single"):
                    self.st.cfg.view_mode = body["view_mode"]
                if body.get("cam") or body.get("camera_id"):
                    cam = self._resolve_cam(query, body)
                    need_restart = False
                    if "label" in body and str(body["label"]).strip():
                        cam.slot.label = str(body["label"]).strip()[:32]
                    if "video_index" in body and body["video_index"] is not None:
                        new_vidx = int(body["video_index"])
                        if cam.slot.video_index != new_vidx:
                            # Never allow two camera slots to open the same physical video device simultaneously
                            # (causes macOS CoreMediaIO stride corruption when resolutions differ).
                            # If another slot owns new_vidx, atomically swap video + USB bindings between them.
                            other = next(
                                (c for c in self.st.ordered_cameras() if c.slot.id != cam.slot.id and c.slot.video_index == new_vidx),
                                None,
                            )
                            if other is not None:
                                cam_was_running = cam.worker.status()["running"]
                                other_was_running = other.worker.status()["running"]
                                # Stop BOTH workers BEFORE restarting either so two ffmpeg processes
                                # never overlap on the same physical camera at conflicting resolutions.
                                if cam_was_running:
                                    cam.worker.stop(keep_restarting=True)
                                if other_was_running:
                                    other.worker.stop(keep_restarting=True)
                                cam.slot.video_index, other.slot.video_index = other.slot.video_index, cam.slot.video_index
                                cam.slot.video_device_id, other.slot.video_device_id = other.slot.video_device_id, cam.slot.video_device_id
                                cam.slot.usb_bus, other.slot.usb_bus = other.slot.usb_bus, cam.slot.usb_bus
                                cam.slot.usb_address, other.slot.usb_address = other.slot.usb_address, cam.slot.usb_address
                                cam.slot.usb_serial, other.slot.usb_serial = other.slot.usb_serial, cam.slot.usb_serial
                                cam.uvc.rebind_usb(cam.slot.usb_bus, cam.slot.usb_address)
                                other.uvc.rebind_usb(other.slot.usb_bus, other.slot.usb_address)
                                cam.xu.invalidate_cache()
                                other.xu.invalidate_cache()
                                time.sleep(0.25)
                                if cam_was_running:
                                    cam.worker.start()
                                if other_was_running:
                                    other.worker.start()
                                need_restart = False
                            else:
                                cam.slot.video_index = new_vidx
                                need_restart = True
                                # Auto-sync USB controller handle to match the newly bound physical video device
                                try:
                                    devs = list_capture_devices(self.st.cfg.resolved_ffmpeg())
                                    vdev = next((d for d in devs.get("video", []) if d["index"] == new_vidx), None)
                                    cam.slot.video_device_id = str(vdev.get("device_id") or "") if vdev else ""
                                    if vdev and vdev.get("usb_bus") is not None:
                                        usb_devs = enumerate_obsbot_usb_devices(self.st.cfg.resolved_libusb(), self.st.cfg.vid)
                                        used_other = {
                                            (c.slot.usb_bus, c.slot.usb_address)
                                            for c in self.st.ordered_cameras()
                                            if c.slot.id != cam.slot.id and c.slot.usb_bus is not None and c.slot.usb_address is not None
                                        }
                                        ud = next(
                                            (u for u in usb_devs if u["usb_bus"] == vdev["usb_bus"] and (u["usb_bus"], u["usb_address"]) not in used_other),
                                            None,
                                        )
                                        if ud:
                                            cam.slot.usb_bus = ud["usb_bus"]
                                            cam.slot.usb_address = ud["usb_address"]
                                            cam.slot.usb_serial = ""
                                            cam.uvc.rebind_usb(ud["usb_bus"], ud["usb_address"])
                                            cam.xu.invalidate_cache()
                                    else:
                                        cam.slot.usb_bus = -1
                                        cam.slot.usb_address = -1
                                        cam.slot.usb_serial = ""
                                        cam.uvc.rebind_usb(-1, -1)
                                        cam.xu.invalidate_cache()
                                except Exception:
                                    pass
                    if "audio_index" in body:
                        val = body["audio_index"]
                        cam.slot.audio_index = -1 if val in (None, "", -1, "-1") else int(val)
                    if body.get("quality") in QUALITY_PRESETS:
                        if cam.slot.quality != body["quality"]:
                            cam.slot.quality = body["quality"]
                            need_restart = True
                    if body.get("mjpeg_quality") is not None:
                        mq = max(1, min(15, int(body["mjpeg_quality"])))
                        if cam.slot.mjpeg_quality != mq:
                            cam.slot.mjpeg_quality = mq
                            need_restart = True
                    if need_restart and cam.worker.status()["running"]:
                        cam.worker.restart()
                save_config(self.st.cfg)
                self._send_json({
                    "ok": True,
                    "view_mode": self.st.cfg.view_mode,
                    "cameras": [c.status_dict() for c in self.st.ordered_cameras()],
                })
                return

            if path == "/api/cameras/swap-usb":
                cams = self.st.swap_usb_bindings()
                self._send_json({"ok": True, "cameras": cams})
                return

            if path == "/api/cameras/sync-usb":
                cams = self.st.sync_usb_from_hardware()
                self._send_json({"ok": True, "cameras": cams})
                return

            if path == "/api/cameras/rescan":
                cams = self.st.reconcile_cameras()
                self._send_json({"ok": True, "cameras": cams})
                return

            if path == "/api/cameras/swap-order":
                order = self.st.swap_camera_order()
                self._send_json({
                    "ok": True,
                    "order": order,
                    "cameras": [c.status_dict() for c in self.st.ordered_cameras()],
                })
                return

            if path == "/api/cameras/identify":
                cam = self._resolve_cam(query, body)
                res = cam.identify_blink()
                self._send_json({"ok": True, **res})
                return

            if path == "/api/ptz/move":
                cam = self._resolve_cam(query, body)
                cam.xu.ensure_awake()
                ptz = cam.uvc.set_ptz(
                    pan_deg=body.get("pan_deg"),
                    tilt_deg=body.get("tilt_deg"),
                    zoom=body.get("zoom"),
                )
                self._send_json({"ok": True, "camera_id": cam.slot.id, "ptz": ptz})
                return

            if path == "/api/ptz/step":
                cam = self._resolve_cam(query, body)
                cam.xu.ensure_awake()
                ptz = cam.uvc.step_ptz(
                    dpan_deg=float(body.get("dpan_deg") or 0.0),
                    dtilt_deg=float(body.get("dtilt_deg") or 0.0),
                    dzoom=int(body.get("dzoom") or 0),
                )
                self._send_json({"ok": True, "camera_id": cam.slot.id, "ptz": ptz})
                return

            if path == "/api/ptz/center":
                cam = self._resolve_cam(query, body)
                cam.xu.ensure_awake()
                reset_zoom = bool(body.get("reset_zoom", False))
                try:
                    cam.xu.gimbal_reset()
                    if reset_zoom:
                        cam.xu.set_isp_zoom(1.0)
                except UVCError:
                    pass
                ptz = cam.uvc.center(reset_zoom=reset_zoom)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "ptz": ptz})
                return

            if path == "/api/ptz/home/save":
                save_all = bool(body.get("all"))
                targets = self.st.ordered_cameras() if save_all else [self._resolve_cam(query, body)]
                saved: dict[str, Any] = {}
                errors: dict[str, str] = {}
                for cam in targets:
                    try:
                        ptz = cam.uvc.get_ptz()
                    except UVCError as exc:
                        if not save_all:
                            raise
                        errors[cam.slot.id] = str(exc)
                        continue
                    zf = None
                    try:
                        zf = cam.xu.get_zoom_factor()
                    except UVCError:
                        pass
                    home = {
                        "pan_deg": ptz["pan_deg"],
                        "tilt_deg": ptz["tilt_deg"],
                        "zoom": ptz["zoom"],
                        "zoom_factor": zf if zf is not None else 1.0,
                    }
                    cam.slot.home_ptz = home
                    saved[cam.slot.id] = home
                if saved:
                    save_config(self.st.cfg)
                self._send_json({
                    "ok": len(saved) > 0,
                    "saved": saved,
                    "errors": errors,
                    "cameras": [c.status_dict() for c in self.st.ordered_cameras()],
                }, 200 if saved else 500)
                return

            if path == "/api/ptz/home/goto":
                cam = self._resolve_cam(query, body)
                cam.xu.ensure_awake()
                home = cam.slot.home_ptz
                if isinstance(home, dict) and "pan_deg" in home and "tilt_deg" in home:
                    if home.get("zoom_factor") is not None:
                        try:
                            cam.xu.set_isp_zoom(float(home["zoom_factor"]))
                        except UVCError:
                            pass
                    ptz = cam.uvc.set_ptz(
                        pan_deg=float(home["pan_deg"]),
                        tilt_deg=float(home["tilt_deg"]),
                        zoom=int(home.get("zoom", 0)),
                    )
                    self._send_json({"ok": True, "camera_id": cam.slot.id, "used_custom_home": True, "home": home, "ptz": ptz})
                    return
                # Fallback to hardware center (0, 0) when no custom home is saved
                try:
                    cam.xu.gimbal_reset()
                    cam.xu.set_isp_zoom(1.0)
                except UVCError:
                    pass
                ptz = cam.uvc.center(reset_zoom=True)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "used_custom_home": False, "ptz": ptz})
                return

            if path == "/api/ptz/home/clear":
                cam = self._resolve_cam(query, body)
                cam.slot.home_ptz = None
                save_config(self.st.cfg)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "cameras": [c.status_dict() for c in self.st.ordered_cameras()]})
                return

            if path == "/api/ptz/velocity":
                cam = self._resolve_cam(query, body)
                cam.xu.ensure_awake()
                res = cam.xu.gimbal_velocity(
                    pitch=float(body.get("pitch") or 0.0),
                    yaw=float(body.get("yaw") or 0.0),
                )
                self._send_json({"ok": True, "camera_id": cam.slot.id, "velocity": res})
                return

            if path == "/api/vendor/set":
                cam = self._resolve_cam(query, body)
                applied: dict[str, Any] = {}
                if "ai_mode" in body:
                    if str(body["ai_mode"]).strip().lower() not in ("off", "0"):
                        cam.xu.ensure_awake()
                    applied["ai_mode"] = cam.xu.set_ai_mode(body["ai_mode"])
                if "sleep" in body:
                    applied["sleep"] = cam.xu.set_sleep(bool(body["sleep"]))
                if "hdr" in body:
                    applied["hdr"] = cam.xu.set_hdr(bool(body["hdr"]))
                if "mirror" in body:
                    applied["mirror"] = cam.xu.set_mirror(bool(body["mirror"]))
                if "face_ae" in body:
                    applied["face_ae"] = cam.xu.set_face_ae(bool(body["face_ae"]))
                if "face_af" in body:
                    applied["face_af"] = cam.xu.set_face_af(bool(body["face_af"]))
                if "noise_reduction" in body:
                    applied["noise_reduction"] = cam.xu.set_noise_reduction(bool(body["noise_reduction"]))
                if "auto_gain" in body:
                    applied["auto_gain"] = cam.xu.set_auto_gain(bool(body["auto_gain"]))
                if "mic_during_sleep" in body:
                    applied["mic_during_sleep"] = cam.xu.set_mic_during_sleep(bool(body["mic_during_sleep"]))
                if "pickup_distance" in body:
                    applied["pickup_distance"] = cam.xu.set_pickup_distance(int(body["pickup_distance"]))
                if "status_light" in body:
                    applied["status_light"] = cam.xu.set_status_light(int(body["status_light"]))
                if "auto_sleep_enabled" in body or "auto_sleep_sec" in body:
                    cur = cam.xu.get_status()
                    en = bool(body.get("auto_sleep_enabled", cur["auto_sleep_enabled"]))
                    sec = int(body.get("auto_sleep_sec", cur["auto_sleep_sec"] or 120))
                    applied.update(cam.xu.set_auto_sleep(en, sec))
                if "zoom_factor" in body:
                    applied["zoom_factor"] = cam.xu.set_isp_zoom(float(body["zoom_factor"]))
                if "gimbal_reverse" in body:
                    applied["gimbal_reverse"] = cam.xu.gimbal_reverse(bool(body["gimbal_reverse"]))
                g_keys = ("gesture_all", "gesture_locked_target", "gesture_zoom", "gesture_dynamic_zoom", "gesture_direction_flip", "gesture_zoom_factor")
                if any(k in body for k in g_keys):
                    applied["gestures"] = cam.xu.set_gestures(
                        locked_target=body.get("gesture_locked_target"),
                        zoom=body.get("gesture_zoom"),
                        dynamic_zoom=body.get("gesture_dynamic_zoom"),
                        direction_flip=body.get("gesture_direction_flip"),
                        zoom_factor=body.get("gesture_zoom_factor"),
                        all_enabled=body.get("gesture_all"),
                    )
                self._send_json({
                    "ok": True,
                    "camera_id": cam.slot.id,
                    "applied": applied,
                    "vendor": cam.xu.get_status(include_queries=False),
                })
                return

            if path == "/api/hw-presets/save":
                if "slot" not in body or body["slot"] is None:
                    self._send_json({"ok": False, "error": "Provide hardware preset slot (0, 1, or 2)"}, 400)
                    return
                cam = self._resolve_cam(query, body)
                res = cam.xu.save_hw_preset(int(body["slot"]), str(body.get("name") or ""))
                self._send_json({"ok": True, "camera_id": cam.slot.id, "saved": res, "hw_presets": cam.xu.list_hw_presets()})
                return

            if path == "/api/hw-presets/recall":
                if "slot" not in body or body["slot"] is None:
                    self._send_json({"ok": False, "error": "Provide hardware preset slot (0, 1, or 2)"}, 400)
                    return
                cam = self._resolve_cam(query, body)
                cam.xu.ensure_awake()
                res = cam.xu.recall_hw_preset(int(body["slot"]))
                self._send_json({"ok": True, "camera_id": cam.slot.id, "recalled": res})
                return

            if path == "/api/control":
                cam = self._resolve_cam(query, body)
                if "controls" in body and isinstance(body["controls"], dict):
                    applied = {k: cam.uvc.set_control(k, v) for k, v in body["controls"].items()}
                    self._send_json({"ok": True, "camera_id": cam.slot.id, "applied": applied})
                    return
                name = body.get("name")
                if not name or "value" not in body:
                    self._send_json({"ok": False, "error": "Provide name and value"}, 400)
                    return
                val = cam.uvc.set_control(str(name), body["value"])
                self._send_json({"ok": True, "camera_id": cam.slot.id, "name": name, "value": val})
                return

            if path == "/api/controls/reset":
                cam = self._resolve_cam(query, body)
                res = cam.uvc.reset_image_defaults()
                self._send_json({"ok": True, "camera_id": cam.slot.id, "reset": res, "controls": cam.uvc.get_all_controls()})
                return

            if path == "/api/presets/save":
                cam = self._resolve_cam(query, body)
                pid = str(body.get("id") or "").strip()
                if not pid:
                    self._send_json({"ok": False, "error": "Preset id is required"}, 400)
                    return
                ptz = cam.uvc.get_ptz()
                presets = load_presets()
                presets[pid] = {
                    "id": pid,
                    "camera_id": cam.slot.id,
                    "name": str(body.get("name") or f"Preset {pid}").strip(),
                    "pan_deg": ptz["pan_deg"],
                    "tilt_deg": ptz["tilt_deg"],
                    "zoom": ptz["zoom"],
                }
                save_presets(presets)
                self._send_json({"ok": True, "camera_id": cam.slot.id, "preset": presets[pid], "presets": presets})
                return

            if path == "/api/presets/goto":
                cam = self._resolve_cam(query, body)
                pid = str(body.get("id") or "").strip()
                presets = load_presets()
                if pid not in presets:
                    self._send_json({"ok": False, "error": f"Preset '{pid}' not found"}, 404)
                    return
                p = presets[pid]
                cam.xu.ensure_awake()
                ptz = cam.uvc.set_ptz(pan_deg=p["pan_deg"], tilt_deg=p["tilt_deg"], zoom=p["zoom"])
                self._send_json({"ok": True, "camera_id": cam.slot.id, "preset": p, "ptz": ptz})
                return

            if path == "/api/stream/quality":
                cam = self._resolve_cam(query, body)
                if cam.media.recording_status().get("recording"):
                    self._send_json({"ok": False, "error": "请先停止录像再切换画质或帧率"}, 400)
                    return
                q = body.get("quality")
                if q is not None:
                    if q not in QUALITY_PRESETS:
                        self._send_json({"ok": False, "error": f"Unknown quality '{q}'. Choose from: {list(QUALITY_PRESETS)}"}, 400)
                        return
                    cam.slot.quality = q
                    if cam.slot.id == self.st.camera_order[0]:
                        self.st.cfg.quality = q
                if body.get("mjpeg_quality") is not None:
                    mq = max(1, min(15, int(body["mjpeg_quality"])))
                    cam.slot.mjpeg_quality = mq
                    if cam.slot.id == self.st.camera_order[0]:
                        self.st.cfg.mjpeg_quality = mq
                save_config(self.st.cfg)
                if cam.worker.status()["running"]:
                    cam.worker.restart()
                self._send_json({"ok": True, "camera_id": cam.slot.id, "stream": cam.worker.status()})
                return

            if path == "/api/stream/stop":
                cam = self._resolve_cam(query, body)
                if not cam.media.recording_status()["recording"]:
                    cam.worker.stop()
                self._send_json({"ok": True, "camera_id": cam.slot.id, "stream": cam.worker.status()})
                return

            if path == "/api/stream/stop-all":
                for c in self.st.ordered_cameras():
                    if not c.media.recording_status()["recording"]:
                        c.worker.stop()
                self._send_json({
                    "ok": True,
                    "streams": {c.slot.id: c.worker.status() for c in self.st.ordered_cameras()},
                })
                return

            if path == "/api/snapshot":
                cam = self._resolve_cam(query, body)
                item = cam.media.save_snapshot(label=str(body.get("label") or "snap"))
                self._send_json({"ok": True, "camera_id": cam.slot.id, "capture": item})
                return

            if path == "/api/record/timed":
                if self.client_address[0] != "127.0.0.1" or body.get("boot_id") != self.st.boot_id:
                    raise ValueError("Timed recordings require the current local console")
                duration = float(body.get("duration", 0))
                if not math.isfinite(duration) or duration < .5:
                    raise ValueError("Invalid recording duration")
                cams = self.st.ordered_cameras() if body.get("all") else [self._resolve_cam(query, body)]
                for c in cams:
                    c.xu.ensure_awake()
                result = record_for(
                    [c.media for c in cams], duration, bool(body.get("with_audio")),
                    str(body.get("label") or "cli"), list_capture_devices(self.st.cfg.resolved_ffmpeg()),
                    lambda: self.st.shutting_down or self._client_disconnected(),
                )
                if not self._client_disconnected():
                    self._send_json(result)
                return

            if path == "/api/record/start":
                cam = self._resolve_cam(query, body)
                st = cam.media.start_recording(
                    with_audio=bool(body.get("with_audio", True)),
                    label=str(body.get("label") or "rec"),
                )
                self._send_json({"ok": True, "camera_id": cam.slot.id, "recording": st})
                return

            if path == "/api/record/stop":
                cam = self._resolve_cam(query, body)
                st = cam.media.stop_recording()
                self._send_json({"ok": not st["last_error"], "error": st["last_error"],
                                 "camera_id": cam.slot.id, "recording": st})
                return

            if path == "/api/media/open-folder":
                kind = str(body.get("kind") or "recordings")
                cam = self.st.get_camera()
                folder = cam.media.captures_dir if kind == "captures" else cam.media.recordings_dir
                open_folder_in_file_manager(folder)
                self._send_json({"ok": True, "path": str(folder)})
                return

            if path == "/api/record/start-all":
                with_audio = bool(body.get("with_audio", True))
                label = str(body.get("label") or "sync")
                av_devs = list_capture_devices(self.st.cfg.resolved_ffmpeg())
                results: dict[str, Any] = {}
                errors: dict[str, str] = {}
                lock = threading.Lock()

                clock = RecordingClock()

                def _start_one(c: CameraUnit) -> None:
                    try:
                        st = c.media.start_recording(with_audio=with_audio, label=label, av_devices=av_devs, clock=clock)
                        with lock:
                            results[c.slot.id] = st
                    except Exception as exc:
                        with lock:
                            errors[c.slot.id] = str(exc)

                threads = [threading.Thread(target=_start_one, args=(c,)) for c in self.st.ordered_cameras()]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                clock.begin()
                self._send_json({
                    "ok": len(results) > 0,
                    "recordings": results,
                    "errors": errors,
                }, 200 if results else 500)
                return

            if path == "/api/record/stop-all":
                results = {}
                lock = threading.Lock()

                stop_at = time.monotonic()

                def _stop_one(c: CameraUnit) -> None:
                    st = c.media.stop_recording(stop_at)
                    with lock:
                        results[c.slot.id] = st

                threads = [threading.Thread(target=_stop_one, args=(c,)) for c in self.st.ordered_cameras()]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                failures = [f"{k}: {v['last_error']}" for k, v in results.items() if v["last_error"]]
                self._send_json({"ok": not failures, "error": " | ".join(failures), "recordings": results})
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, 404)
        except (ValueError, KeyError, TypeError) as exc:
            LOGGER.warning("HTTP %s %s -> 400: %s", self.command, path, exc)
            self._send_json({"ok": False, "error": str(exc)}, 400)
        except (UVCError, RuntimeError) as exc:
            LOGGER.warning("HTTP %s %s -> 500: %s", self.command, path, exc)
            self._send_json({"ok": False, "error": str(exc)}, 500)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path.startswith("/api/presets/"):
                pid = urllib.parse.unquote(path[len("/api/presets/"):])
                presets = load_presets()
                if pid not in presets:
                    self._send_json({"ok": False, "error": "Preset not found"}, 404)
                    return
                del presets[pid]
                save_presets(presets)
                self._send_json({"ok": True, "presets": presets})
                return

            if path.startswith("/api/captures/"):
                name = urllib.parse.unquote(path[len("/api/captures/"):])
                cam = self.st.get_camera()
                ok = cam.media.delete_file(cam.media.captures_dir, name)
                self._send_json({"ok": ok, "deleted": name}, 200 if ok else 404)
                return

            if path.startswith("/api/recordings/"):
                name = urllib.parse.unquote(path[len("/api/recordings/"):])
                cam = self.st.get_camera()
                ok = cam.media.delete_file(cam.media.recordings_dir, name)
                self._send_json({"ok": ok, "deleted": name}, 200 if ok else 404)
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, 404)
        except (ValueError, RuntimeError) as exc:
            LOGGER.warning("HTTP DELETE %s -> 400: %s", path, exc)
            self._send_json({"ok": False, "error": str(exc)}, 400)


def main() -> int:
    _setup_logging()
    cfg = load_config()
    state = ConsoleState(cfg)
    atexit.register(state.shutdown)
    httpd = ConsoleHTTPServer((cfg.listen_host, cfg.listen_port), ConsoleHandler, state)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        LOGGER.info("Received signal %s, shutting down...", _signum)
        # Never acquire locks or join threads inside a signal handler; shut down from a helper thread.
        threading.Thread(target=httpd.shutdown, name="obsbot-sig-shutdown", daemon=True).start()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    url = f"http://{cfg.listen_host}:{cfg.listen_port}"
    LOGGER.info("OBSBOT Camera Console listening on %s", url)
    LOGGER.info("  ffmpeg : %s", cfg.resolved_ffmpeg())
    LOGGER.info("  libusb : %s", cfg.resolved_libusb())
    for c in state.ordered_cameras():
        LOGGER.info(
            "  camera : %s (%s) video=%s dev_id=%s audio=%s usb=bus:%s/addr:%s quality=%s",
            c.slot.id, c.slot.label, c.slot.video_index, c.slot.video_device_id,
            c.slot.audio_index, c.slot.usb_bus, c.slot.usb_address, c.slot.quality,
        )
    try:
        httpd.serve_forever()
    finally:
        state.shutdown()
        LOGGER.info("OBSBOT Camera Console stopped.")
    return 0
