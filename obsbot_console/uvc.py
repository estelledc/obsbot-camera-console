"""Zero-dependency USB/UVC controller for OBSBOT cameras via ctypes + libusb-1.0."""

from __future__ import annotations

import ctypes
import struct
import threading
from dataclasses import dataclass
from typing import Any

from .config import OBSBOT_KNOWN_PIDS, OBSBOT_VID, find_libusb

# UVC class-specific control requests
UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81
UVC_GET_MIN = 0x82
UVC_GET_MAX = 0x83
UVC_GET_RES = 0x84
UVC_GET_LEN = 0x85
UVC_GET_INFO = 0x86
UVC_GET_DEF = 0x87

ARCSEC_PER_DEG = 3600


class UVCError(RuntimeError):
    """Raised when a USB/UVC operation fails."""


@dataclass(frozen=True)
class UVCControlSpec:
    name: str
    unit: int
    selector: int
    fmt: str
    group: str
    label: str


# Verified against OBSBOT Tiny SE (VID 0x3564, PID 0xfeff):
# Camera Terminal = Unit 1, Extension Unit = Unit 2, Processing Unit = Unit 3
UVC_CONTROLS: dict[str, UVCControlSpec] = {
    "ae_mode": UVCControlSpec("ae_mode", 1, 0x02, "<B", "exposure", "Auto Exposure Mode"),
    "exposure": UVCControlSpec("exposure", 1, 0x04, "<I", "exposure", "Exposure Time"),
    "focus": UVCControlSpec("focus", 1, 0x06, "<H", "lens", "Focus"),
    "focus_auto": UVCControlSpec("focus_auto", 1, 0x08, "<B", "lens", "Auto Focus"),
    "zoom": UVCControlSpec("zoom", 1, 0x0B, "<H", "ptz", "Zoom"),
    "pan_tilt": UVCControlSpec("pan_tilt", 1, 0x0D, "<ii", "ptz", "Pan/Tilt"),
    "roll": UVCControlSpec("roll", 1, 0x0F, "<h", "ptz", "Roll"),
    "backlight": UVCControlSpec("backlight", 3, 0x01, "<H", "image", "Backlight Comp"),
    "brightness": UVCControlSpec("brightness", 3, 0x02, "<h", "image", "Brightness"),
    "contrast": UVCControlSpec("contrast", 3, 0x03, "<H", "image", "Contrast"),
    "gain": UVCControlSpec("gain", 3, 0x04, "<H", "exposure", "Gain"),
    "power_line_freq": UVCControlSpec("power_line_freq", 3, 0x05, "<B", "image", "Power Line Freq"),
    "hue": UVCControlSpec("hue", 3, 0x06, "<h", "image", "Hue"),
    "saturation": UVCControlSpec("saturation", 3, 0x07, "<H", "image", "Saturation"),
    "sharpness": UVCControlSpec("sharpness", 3, 0x08, "<H", "image", "Sharpness"),
    "wb_temp": UVCControlSpec("wb_temp", 3, 0x0A, "<H", "image", "White Balance Temp"),
    "wb_auto": UVCControlSpec("wb_auto", 3, 0x0B, "<B", "image", "Auto White Balance"),
}

SCALAR_CONTROLS = {k: v for k, v in UVC_CONTROLS.items() if k != "pan_tilt"}


def deg_to_arcsec(deg: float) -> int:
    return int(round(deg * ARCSEC_PER_DEG))


def arcsec_to_deg(arcsec: int) -> float:
    return round(arcsec / ARCSEC_PER_DEG, 2)


def clamp(val: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, val))


class OBSBOTUVCController:
    """Thread-safe direct USB/UVC controller for OBSBOT cameras."""

    def __init__(self, vid: int = OBSBOT_VID, pid: int = 0xFEFF, libusb_path: str | None = None):
        self.vid = vid
        self.pid = pid
        self.libusb_path = libusb_path or find_libusb()
        self._lock = threading.RLock()
        self._lib: ctypes.CDLL | None = None
        self._ctx: ctypes.c_void_p | None = None
        self._handle: ctypes.c_void_p | None = None
        self._vc_iface = 0
        self._ranges_cache: dict[str, dict[str, Any]] = {}

    def _ensure_lib(self) -> ctypes.CDLL:
        if self._lib is not None:
            return self._lib
        if not self.libusb_path:
            raise UVCError("libusb-1.0 not found. Install via `brew install libusb` or set OBSBOT_LIBUSB.")
        lib = ctypes.CDLL(self.libusb_path)
        lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_init.restype = ctypes.c_int
        lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
        lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
        lib.libusb_control_transfer.argtypes = [
            ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
            ctypes.c_uint16, ctypes.c_uint16, ctypes.c_char_p, ctypes.c_uint16, ctypes.c_uint,
        ]
        lib.libusb_control_transfer.restype = ctypes.c_int
        lib.libusb_close.argtypes = [ctypes.c_void_p]
        lib.libusb_exit.argtypes = [ctypes.c_void_p]
        ctx = ctypes.c_void_p()
        rc = lib.libusb_init(ctypes.byref(ctx))
        if rc != 0:
            raise UVCError(f"libusb_init failed: {rc}")
        self._lib = lib
        self._ctx = ctx
        return lib

    def _ensure_handle(self) -> ctypes.c_void_p:
        lib = self._ensure_lib()
        if self._handle:
            return self._handle
        h = lib.libusb_open_device_with_vid_pid(self._ctx, self.vid, self.pid)
        if not h:
            # Try other known OBSBOT PIDs if default PID not present
            for alt_pid in OBSBOT_KNOWN_PIDS:
                if alt_pid == self.pid:
                    continue
                h = lib.libusb_open_device_with_vid_pid(self._ctx, self.vid, alt_pid)
                if h:
                    self.pid = alt_pid
                    break
        if not h:
            raise UVCError(f"OBSBOT USB device (VID 0x{self.vid:04x}, PID 0x{self.pid:04x}) not connected.")
        self._handle = h
        return h

    def close(self) -> None:
        with self._lock:
            if self._lib and self._handle:
                self._lib.libusb_close(self._handle)
                self._handle = None
            self._ranges_cache.clear()

    def _xfer(self, req_type: int, req: int, wval: int, widx: int, buf: Any, length: int, timeout_ms: int = 800) -> int:
        with self._lock:
            lib = self._ensure_lib()
            h = self._ensure_handle()
            r = lib.libusb_control_transfer(h, req_type, req, wval, widx, buf, length, timeout_ms)
            if r < 0:
                # Re-open once on disconnect/pipe error
                self.close()
                h = self._ensure_handle()
                r = lib.libusb_control_transfer(h, req_type, req, wval, widx, buf, length, timeout_ms)
            return r

    def uvc_get_raw(self, unit: int, selector: int, req: int, length: int) -> bytes:
        buf = ctypes.create_string_buffer(length)
        r = self._xfer(0xA1, req, selector << 8, (unit << 8) | self._vc_iface, buf, length)
        if r != length:
            raise UVCError(f"UVC GET(unit={unit}, cs=0x{selector:02x}, req=0x{req:02x}) failed: {r}")
        return buf.raw[:r]

    def uvc_set_raw(self, unit: int, selector: int, payload: bytes) -> None:
        buf = ctypes.create_string_buffer(payload, len(payload))
        r = self._xfer(0x21, UVC_SET_CUR, selector << 8, (unit << 8) | self._vc_iface, buf, len(payload))
        if r != len(payload):
            raise UVCError(f"UVC SET(unit={unit}, cs=0x{selector:02x}) failed: {r}")

    def _unpack(self, spec: UVCControlSpec, raw: bytes) -> Any:
        vals = struct.unpack(spec.fmt, raw)
        return vals[0] if len(vals) == 1 else list(vals)

    def get_control_meta(self, name: str) -> dict[str, Any]:
        if name in self._ranges_cache:
            return self._ranges_cache[name]
        spec = UVC_CONTROLS[name]
        sz = struct.calcsize(spec.fmt)
        meta: dict[str, Any] = {
            "name": spec.name,
            "label": spec.label,
            "group": spec.group,
            "unit": spec.unit,
            "selector": spec.selector,
        }
        for key, req in (("min", UVC_GET_MIN), ("max", UVC_GET_MAX), ("def", UVC_GET_DEF)):
            try:
                meta[key] = self._unpack(spec, self.uvc_get_raw(spec.unit, spec.selector, req, sz))
            except UVCError:
                meta[key] = None
        self._ranges_cache[name] = meta
        return meta

    def get_control(self, name: str) -> Any:
        if name not in UVC_CONTROLS:
            raise UVCError(f"Unknown control: {name}")
        spec = UVC_CONTROLS[name]
        sz = struct.calcsize(spec.fmt)
        return self._unpack(spec, self.uvc_get_raw(spec.unit, spec.selector, UVC_GET_CUR, sz))

    def set_control(self, name: str, value: Any) -> Any:
        if name not in UVC_CONTROLS:
            raise UVCError(f"Unknown control: {name}")
        spec = UVC_CONTROLS[name]
        if name == "pan_tilt":
            pan, tilt = int(value[0]), int(value[1])
            meta = self.get_control_meta("pan_tilt")
            if isinstance(meta.get("min"), list) and isinstance(meta.get("max"), list):
                pan = clamp(pan, meta["min"][0], meta["max"][0])
                tilt = clamp(tilt, meta["min"][1], meta["max"][1])
            self.uvc_set_raw(spec.unit, spec.selector, struct.pack(spec.fmt, pan, tilt))
            return [pan, tilt]

        val = int(value)
        meta = self.get_control_meta(name)
        lo, hi = meta.get("min"), meta.get("max")
        if isinstance(lo, int) and isinstance(hi, int) and hi > lo:
            val = clamp(val, lo, hi)
        self.uvc_set_raw(spec.unit, spec.selector, struct.pack(spec.fmt, val))
        return val

    def get_ptz(self) -> dict[str, Any]:
        pan_a, tilt_a = self.get_control("pan_tilt")
        zoom = self.get_control("zoom")
        pt_meta = self.get_control_meta("pan_tilt")
        z_meta = self.get_control_meta("zoom")
        min_pt = pt_meta.get("min") or [-468000, -324000]
        max_pt = pt_meta.get("max") or [468000, 324000]
        pan_deg = arcsec_to_deg(pan_a)
        tilt_deg = arcsec_to_deg(tilt_a)
        return {
            "pan_deg": pan_deg,
            "tilt_deg": tilt_deg,
            "pan_arcsec": pan_a,
            "tilt_arcsec": tilt_a,
            "zoom": zoom,
            "limits": {
                "pan_deg": [arcsec_to_deg(min_pt[0]), arcsec_to_deg(max_pt[0])],
                "tilt_deg": [arcsec_to_deg(min_pt[1]), arcsec_to_deg(max_pt[1])],
                "zoom": [z_meta.get("min", 0), z_meta.get("max", 12)],
            },
            "sleeping_hint": tilt_deg <= -75.0,
        }

    def set_ptz(self, pan_deg: float | None = None, tilt_deg: float | None = None, zoom: int | None = None) -> dict[str, Any]:
        if pan_deg is not None or tilt_deg is not None:
            cur_pan, cur_tilt = self.get_control("pan_tilt")
            new_pan = deg_to_arcsec(pan_deg) if pan_deg is not None else cur_pan
            new_tilt = deg_to_arcsec(tilt_deg) if tilt_deg is not None else cur_tilt
            self.set_control("pan_tilt", (new_pan, new_tilt))
        if zoom is not None:
            self.set_control("zoom", int(zoom))
        return self.get_ptz()

    def step_ptz(self, dpan_deg: float = 0.0, dtilt_deg: float = 0.0, dzoom: int = 0) -> dict[str, Any]:
        cur = self.get_ptz()
        new_pan = cur["pan_deg"] + dpan_deg if dpan_deg else None
        new_tilt = cur["tilt_deg"] + dtilt_deg if dtilt_deg else None
        new_zoom = cur["zoom"] + dzoom if dzoom else None
        return self.set_ptz(pan_deg=new_pan, tilt_deg=new_tilt, zoom=new_zoom)

    def center(self, reset_zoom: bool = False) -> dict[str, Any]:
        return self.set_ptz(pan_deg=0.0, tilt_deg=0.0, zoom=0 if reset_zoom else None)

    def get_all_controls(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for name in UVC_CONTROLS:
            meta = dict(self.get_control_meta(name))
            try:
                meta["cur"] = self.get_control(name)
            except UVCError as exc:
                meta["cur"] = None
                meta["error"] = str(exc)
            out[name] = meta
        return out

    def reset_image_defaults(self) -> dict[str, Any]:
        results: dict[str, Any] = {}
        for name in ("brightness", "contrast", "hue", "saturation", "sharpness", "backlight", "wb_auto", "focus_auto", "ae_mode"):
            meta = self.get_control_meta(name)
            if meta.get("def") is not None:
                try:
                    results[name] = self.set_control(name, meta["def"])
                except UVCError as exc:
                    results[name] = {"error": str(exc)}
        return results

    def probe_device_info(self) -> dict[str, Any]:
        connected = False
        err = None
        ptz = None
        try:
            self._ensure_handle()
            connected = True
            ptz = self.get_ptz()
        except UVCError as exc:
            err = str(exc)
        return {
            "connected": connected,
            "vid": f"0x{self.vid:04x}",
            "pid": f"0x{self.pid:04x}",
            "model": OBSBOT_KNOWN_PIDS.get(self.pid, f"OBSBOT (0x{self.pid:04x})"),
            "libusb": self.libusb_path,
            "ptz": ptz,
            "error": err,
        }
