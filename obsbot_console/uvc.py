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


class _LibusbDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


def _configure_libusb(lib: ctypes.CDLL) -> None:
    lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_init.restype = ctypes.c_int
    lib.libusb_open_device_with_vid_pid.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16]
    lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p
    lib.libusb_get_device_list.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))]
    lib.libusb_get_device_list.restype = ctypes.c_ssize_t
    lib.libusb_free_device_list.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_int]
    lib.libusb_free_device_list.restype = None
    lib.libusb_get_device_descriptor.argtypes = [ctypes.c_void_p, ctypes.POINTER(_LibusbDeviceDescriptor)]
    lib.libusb_get_device_descriptor.restype = ctypes.c_int
    lib.libusb_get_bus_number.argtypes = [ctypes.c_void_p]
    lib.libusb_get_bus_number.restype = ctypes.c_uint8
    lib.libusb_get_device_address.argtypes = [ctypes.c_void_p]
    lib.libusb_get_device_address.restype = ctypes.c_uint8
    lib.libusb_open.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_open.restype = ctypes.c_int
    lib.libusb_control_transfer.argtypes = [
        ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
        ctypes.c_uint16, ctypes.c_uint16, ctypes.c_char_p, ctypes.c_uint16, ctypes.c_uint,
    ]
    lib.libusb_control_transfer.restype = ctypes.c_int
    lib.libusb_close.argtypes = [ctypes.c_void_p]
    lib.libusb_exit.argtypes = [ctypes.c_void_p]


def enumerate_obsbot_usb_devices(libusb_path: str | None = None, vid: int = OBSBOT_VID) -> list[dict[str, Any]]:
    """Enumerate all connected OBSBOT USB devices with bus/address identifiers."""
    path = libusb_path or find_libusb()
    if not path:
        return []
    lib = ctypes.CDLL(path)
    _configure_libusb(lib)
    ctx = ctypes.c_void_p()
    if lib.libusb_init(ctypes.byref(ctx)) != 0:
        return []
    devices: list[dict[str, Any]] = []
    dev_list = ctypes.POINTER(ctypes.c_void_p)()
    try:
        cnt = lib.libusb_get_device_list(ctx, ctypes.byref(dev_list))
        if cnt < 0:
            return []
        for i in range(cnt):
            dev = dev_list[i]
            desc = _LibusbDeviceDescriptor()
            if lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != 0:
                continue
            if desc.idVendor != vid:
                continue
            bus = int(lib.libusb_get_bus_number(dev))
            addr = int(lib.libusb_get_device_address(dev))
            devices.append({
                "vid": int(desc.idVendor),
                "pid": int(desc.idProduct),
                "vid_hex": f"0x{desc.idVendor:04x}",
                "pid_hex": f"0x{desc.idProduct:04x}",
                "model": OBSBOT_KNOWN_PIDS.get(int(desc.idProduct), f"OBSBOT (0x{desc.idProduct:04x})"),
                "usb_bus": bus,
                "usb_address": addr,
            })
        devices.sort(key=lambda d: (d["usb_bus"], d["usb_address"]))
    finally:
        if dev_list:
            lib.libusb_free_device_list(dev_list, 1)
        lib.libusb_exit(ctx)
    return devices


class OBSBOTUVCController:
    """Thread-safe direct USB/UVC controller for OBSBOT cameras."""

    def __init__(
        self,
        vid: int = OBSBOT_VID,
        pid: int = 0xFEFF,
        libusb_path: str | None = None,
        usb_bus: int | None = None,
        usb_address: int | None = None,
        strict_usb_binding: bool = False,
    ):
        self.vid = vid
        self.pid = pid
        self.libusb_path = libusb_path or find_libusb()
        self.usb_bus = usb_bus
        self.usb_address = usb_address
        self.strict_usb_binding = strict_usb_binding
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
        _configure_libusb(lib)
        ctx = ctypes.c_void_p()
        rc = lib.libusb_init(ctypes.byref(ctx))
        if rc != 0:
            raise UVCError(f"libusb_init failed: {rc}")
        self._lib = lib
        self._ctx = ctx
        return lib

    def _open_by_bus_address(self, lib: ctypes.CDLL) -> ctypes.c_void_p | None:
        dev_list = ctypes.POINTER(ctypes.c_void_p)()
        cnt = lib.libusb_get_device_list(self._ctx, ctypes.byref(dev_list))
        if cnt < 0:
            return None
        try:
            for i in range(cnt):
                dev = dev_list[i]
                desc = _LibusbDeviceDescriptor()
                if lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != 0:
                    continue
                if desc.idVendor != self.vid:
                    continue
                bus = int(lib.libusb_get_bus_number(dev))
                addr = int(lib.libusb_get_device_address(dev))
                if bus == self.usb_bus and addr == self.usb_address:
                    h = ctypes.c_void_p()
                    rc = lib.libusb_open(dev, ctypes.byref(h))
                    if rc == 0 and h:
                        self.pid = int(desc.idProduct)
                        return h
                    raise UVCError(f"libusb_open(bus={bus}, addr={addr}) failed: {rc}")
        finally:
            if dev_list:
                lib.libusb_free_device_list(dev_list, 1)
        return None

    def _ensure_handle(self) -> ctypes.c_void_p:
        if self.usb_bus == -1:
            raise UVCError("Camera slot is bound to a non-OBSBOT video source (USB control disabled).")
        lib = self._ensure_lib()
        if self._handle:
            return self._handle
        h: ctypes.c_void_p | None = None
        if self.usb_bus is not None and self.usb_address is not None:
            h = self._open_by_bus_address(lib)
            if not h:
                raise UVCError(
                    f"OBSBOT USB device (VID 0x{self.vid:04x}, bus={self.usb_bus}, addr={self.usb_address}) not connected."
                )
        elif self.strict_usb_binding:
            raise UVCError(
                f"OBSBOT USB device (VID 0x{self.vid:04x}) is currently unplugged (no USB bus/address bound)."
            )
        else:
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

    def rebind_usb(self, usb_bus: int | None, usb_address: int | None) -> None:
        with self._lock:
            self.close()
            self.usb_bus = usb_bus
            self.usb_address = usb_address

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
            "usb_bus": self.usb_bus,
            "usb_address": self.usb_address,
            "libusb": self.libusb_path,
            "ptz": ptz,
            "error": err,
        }
