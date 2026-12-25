"""OBSBOT vendor protocol over UVC Extension Unit 2 (60-byte framed & short packets)."""

from __future__ import annotations

import struct
import threading
import time
from typing import Any

from .uvc import OBSBOTUVCController, UVC_GET_CUR, UVCError

XU_UNIT = 2
SEL_COMMAND = 2
SEL_STATUS = 6
PACKET_LEN = 60

MAGIC = 0xAA
FLAGS_COMMAND = 0x25
FLAGS_QUERY = 0x01
FLAGS_QUERY_SLOT = 0x21
FLAGS_RESPONSE = 0x29

DST_ISP = 0x02
DST_GIMBAL = 0x04
DST_SYSTEM = 0x0D

AI_MODES = {0: "off", 1: "group", 2: "human", 3: "hand"}
AI_MODE_BY_NAME = {v: k for k, v in AI_MODES.items()}


def crc16_usb(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc >> 1) ^ 0xA001) if (crc & 1) else (crc >> 1)
    return crc ^ 0xFFFF


def encode_frame(seq: int, flags: int, dst: int, cmd: bytes, payload: bytes = b"") -> bytes:
    if len(payload) > PACKET_LEN - 16:
        raise ValueError("XU payload exceeds 44 bytes")
    p = bytearray(PACKET_LEN)
    p[0] = MAGIC
    p[1] = flags
    struct.pack_into("<HH", p, 2, seq & 0xFFFF, 12)
    p[8] = 0x0A
    p[9] = dst
    p[10:12] = cmd
    struct.pack_into("<H", p, 12, len(payload))
    p[16 : 16 + len(payload)] = payload
    if payload or flags == FLAGS_COMMAND:
        seg_crc = crc16_usb(bytes(p[12 : 16 + len(payload)]))
        struct.pack_into("<H", p, 14, seg_crc)
    token = crc16_usb(bytes(p[:12]))
    struct.pack_into("<H", p, 6, token)
    return bytes(p)


def encode_short(setting_id: int, value_bytes: bytes) -> bytes:
    p = bytearray(PACKET_LEN)
    p[0] = setting_id
    p[1] = len(value_bytes)
    p[2 : 2 + len(value_bytes)] = value_bytes
    return bytes(p)


def decode_response(frame: bytes, seq: int, cmd: bytes) -> tuple[int, bytes] | None:
    if (
        len(frame) < 16
        or frame[0] != MAGIC
        or struct.unpack_from("<H", frame, 2)[0] != (seq & 0xFFFF)
        or frame[10:12] != cmd
    ):
        return None
    plen = struct.unpack_from("<H", frame, 12)[0]
    if 16 + plen > len(frame):
        return None
    return frame[1], frame[16 : 16 + plen]


class OBSBOTVendorController:
    """Controls all OBSBOT Tiny SE hardware vendor features over Extension Unit 2."""

    def __init__(self, uvc: OBSBOTUVCController):
        self.uvc = uvc
        self._lock = threading.RLock()
        self._seq = 1
        self._sys_cache: dict[str, Any] | None = None
        self._gestures_cache: dict[str, Any] | None = None
        self._zoom_factor_cache: float | None = None
        self._hw_presets_cache: list[dict[str, Any]] | None = None

    def invalidate_cache(self) -> None:
        with self._lock:
            self._sys_cache = None
            self._gestures_cache = None
            self._zoom_factor_cache = None
            self._hw_presets_cache = None

    def _next_seq(self) -> int:
        self._seq = (self._seq + 1) & 0xFFFF or 1
        return self._seq

    def _xu_set(self, selector: int, pkt: bytes) -> None:
        self.uvc.uvc_set_raw(XU_UNIT, selector, pkt)

    def _xu_get(self, selector: int) -> bytes:
        return self.uvc.uvc_get_raw(XU_UNIT, selector, UVC_GET_CUR, PACKET_LEN)

    def send_command(self, dst: int, cmd: bytes, payload: bytes = b"", flags: int = FLAGS_COMMAND) -> None:
        with self._lock:
            pkt = encode_frame(self._next_seq(), flags, dst, cmd, payload)
            self._xu_set(SEL_COMMAND, pkt)
            time.sleep(0.02)

    def send_query(self, dst: int, cmd: bytes, payload: bytes = b"", flags: int = FLAGS_QUERY) -> tuple[int, bytes] | None:
        with self._lock:
            seq = self._next_seq()
            pkt = encode_frame(seq, flags, dst, cmd, payload)
            self._xu_set(SEL_COMMAND, pkt)
            for delay in (0.015, 0.025, 0.035, 0.05):
                time.sleep(delay)
                try:
                    rsp = self._xu_get(SEL_COMMAND)
                except UVCError:
                    continue
                dec = decode_response(rsp, seq, cmd)
                if dec is not None:
                    return dec
            return None

    def send_short(self, setting_id: int, value_bytes: bytes, settle_sec: float = 0.05) -> None:
        with self._lock:
            self._xu_set(SEL_STATUS, encode_short(setting_id, value_bytes))
            if settle_sec > 0:
                time.sleep(settle_sec)

    def get_system_info(self, force: bool = False) -> dict[str, Any]:
        if self._sys_cache and not force:
            return dict(self._sys_cache)
        info: dict[str, Any] = {"firmware": None, "serial": None}
        res_v = self.send_query(DST_SYSTEM, b"\x08\x04")
        if res_v and len(res_v[1]) >= 4:
            info["firmware"] = ".".join(str(b) for b in reversed(res_v[1][:4]))
        res_s = self.send_query(DST_SYSTEM, b"\xc8\x18")
        if res_s:
            info["serial"] = res_s[1].rstrip(b"\x00").decode("ascii", errors="replace")
        self._sys_cache = info
        return dict(info)

    def get_gestures(self, force: bool = False) -> dict[str, Any]:
        if self._gestures_cache is not None and not force:
            return dict(self._gestures_cache)
        res = self.send_query(DST_GIMBAL, b"\x04\x01")
        if not res or len(res[1]) < 8:
            return dict(self._gestures_cache) if self._gestures_cache else {}
        b = res[1]
        data = {
            "locked_target": bool(b[3]),
            "zoom": bool(b[4]),
            "dynamic_zoom": bool(b[5]),
            "direction_flip": bool(b[6]),
            "zoom_factor": round(b[7] / 10.0, 1),
        }
        self._gestures_cache = data
        return dict(data)

    def get_zoom_factor(self, force: bool = False) -> float | None:
        if self._zoom_factor_cache is not None and not force:
            return self._zoom_factor_cache
        res = self.send_query(DST_GIMBAL, b"\x04\x68")
        if res and len(res[1]) >= 4:
            self._zoom_factor_cache = round(struct.unpack("<f", res[1][:4])[0], 2)
            return self._zoom_factor_cache
        return self._zoom_factor_cache

    def is_sleeping(self) -> bool | None:
        with self._lock:
            try:
                raw = self._xu_get(SEL_STATUS)
                return bool(raw[2]) if len(raw) >= 3 else None
            except UVCError:
                return None

    def get_quick_status(self) -> dict[str, Any]:
        """Single-packet read of sleep + ai_mode for fast status polling."""
        with self._lock:
            try:
                raw = self._xu_get(SEL_STATUS)
                sleeping = bool(raw[2]) if len(raw) >= 3 else None
                ai_mode = AI_MODES.get(raw[24], str(raw[24])) if len(raw) > 24 else None
                return {"sleeping": sleeping, "ai_mode": ai_mode}
            except UVCError:
                return {"sleeping": None, "ai_mode": None}

    def ensure_awake(self) -> bool:
        """Wake camera if currently in hardware sleep. Returns True if wake was sent."""
        if self.is_sleeping():
            self.set_sleep(False)
            time.sleep(0.35)
            return True
        return False

    def get_status(self, include_queries: bool = True) -> dict[str, Any]:
        with self._lock:
            raw = self._xu_get(SEL_STATUS)
            if len(raw) < 35:
                raise UVCError(f"Short status block ({len(raw)} bytes)")
            auto_sleep_raw = struct.unpack_from("<h", raw, 10)[0]
            ai_code = raw[24]
            gestures = self.get_gestures(force=False) if include_queries else (dict(self._gestures_cache) if self._gestures_cache else {})
            zoom_factor = self.get_zoom_factor(force=False) if include_queries else self._zoom_factor_cache
            return {
                "system": self.get_system_info() if (include_queries or self._sys_cache) else {"firmware": None, "serial": None},
                "sleep": bool(raw[2]),
                "ai_mode": AI_MODES.get(ai_code, str(ai_code)),
                "ai_mode_code": ai_code,
                "hdr": bool(raw[6]),
                "face_ae": bool(raw[7]),
                "face_af": bool(raw[13]),
                "mirror": bool(raw[19]),
                "noise_reduction": bool(raw[8]),
                "auto_gain": bool(raw[25]),
                "mic_during_sleep": bool(raw[16]),
                "mic_enabled": bool(raw[34] & 0x10),
                "pickup_distance": int(raw[34] & 0x0F),
                "auto_sleep_enabled": auto_sleep_raw > 0,
                "auto_sleep_sec": abs(auto_sleep_raw),
                "status_light": int(raw[33]),
                "gestures": gestures,
                "zoom_factor": zoom_factor,
            }

    # --- Write controls ---

    def set_ai_mode(self, mode: int | str) -> str:
        if isinstance(mode, str):
            key = mode.strip().lower()
            if key not in AI_MODE_BY_NAME:
                raise ValueError(f"Invalid AI mode '{mode}'. Choose from: {list(AI_MODE_BY_NAME)}")
            code = AI_MODE_BY_NAME[key]
        else:
            code = int(mode)
            if code not in AI_MODES:
                raise ValueError(f"Invalid AI mode code {code} (0..3)")
        self.send_short(0x16, struct.pack("<H", code), settle_sec=0.05)
        for _ in range(8):
            try:
                raw = self._xu_get(SEL_STATUS)
                if len(raw) > 24 and raw[24] == code:
                    break
            except UVCError:
                pass
            time.sleep(0.03)
        return AI_MODES[code]

    def set_sleep(self, asleep: bool) -> bool:
        self.send_command(DST_ISP, b"\xc2\xa0", struct.pack("<I", 1 if asleep else 0))
        time.sleep(0.25)
        return asleep

    def set_hdr(self, on: bool) -> bool:
        self.send_short(0x01, bytes([1 if on else 0]), settle_sec=0.25)
        return on

    def set_mirror(self, on: bool) -> bool:
        self.send_short(0x14, bytes([1 if on else 0]), settle_sec=0.15)
        return on

    def set_face_ae(self, on: bool) -> bool:
        self.send_short(0x03, bytes([1 if on else 0]), settle_sec=0.12)
        return on

    def set_face_af(self, on: bool) -> bool:
        self.send_command(DST_ISP, b"\x02\x36", struct.pack("<I", 1 if on else 0))
        return on

    def set_noise_reduction(self, on: bool) -> bool:
        self.send_short(0x0A, bytes([1 if on else 0]), settle_sec=0.12)
        return on

    def set_auto_gain(self, on: bool) -> bool:
        self.send_short(0x17, bytes([1 if on else 0]), settle_sec=0.12)
        return on

    def set_mic_during_sleep(self, on: bool) -> bool:
        self.send_short(0x13, bytes([1 if on else 0]), settle_sec=0.12)
        return on

    def set_pickup_distance(self, level: int) -> int:
        lv = max(0, min(2, int(level)))
        self.send_short(0x1B, bytes([lv]), settle_sec=0.12)
        return lv

    def set_status_light(self, level: int) -> int:
        lv = max(0, min(3, int(level)))
        self.send_short(0x1A, bytes([lv]), settle_sec=0.12)
        return lv

    def set_auto_sleep(self, enabled: bool, seconds: int = 120) -> dict[str, Any]:
        sec = max(30, min(3600, abs(int(seconds))))
        val = sec if enabled else (-sec & 0xFFFF)
        self.send_short(0x0B, struct.pack("<H", val), settle_sec=0.12)
        return {"auto_sleep_enabled": enabled, "auto_sleep_sec": sec}

    def set_isp_zoom(self, factor: float) -> float:
        f = max(1.0, min(4.0, float(factor)))
        x100 = int(round(f * 100))
        payload = struct.pack("<II", 2, x100)
        self.send_command(DST_ISP, b"\x42\x19", payload)
        self._zoom_factor_cache = round(x100 / 100.0, 2)
        return self._zoom_factor_cache

    def set_gestures(
        self,
        locked_target: bool | None = None,
        zoom: bool | None = None,
        dynamic_zoom: bool | None = None,
        direction_flip: bool | None = None,
        zoom_factor: float | None = None,
        all_enabled: bool | None = None,
    ) -> dict[str, Any]:
        if all_enabled is not None:
            locked_target = zoom = dynamic_zoom = direction_flip = bool(all_enabled)
        if locked_target is not None:
            self.send_command(DST_GIMBAL, b"\xc4\x30", bytes([1 if locked_target else 0]))
        if zoom is not None:
            self.send_command(DST_GIMBAL, b"\x44\x31", bytes([1 if zoom else 0]))
        if dynamic_zoom is not None:
            self.send_command(DST_GIMBAL, b"\x44\x33", bytes([1 if dynamic_zoom else 0]))
        if direction_flip is not None:
            self.send_command(DST_GIMBAL, b"\xc4\x33", bytes([1 if direction_flip else 0]))
        if zoom_factor is not None:
            f = max(1.0, min(4.0, float(zoom_factor)))
            x100 = int(round(f * 100))
            self.send_command(DST_ISP, b"\x42\x19", struct.pack("<II", 2, x100))
            self.send_command(DST_GIMBAL, b"\x44\x32", struct.pack("<f", x100 / 100.0))
            self._zoom_factor_cache = round(x100 / 100.0, 2)
        return self.get_gestures(force=True)

    def gimbal_reset(self) -> None:
        self.send_query(DST_GIMBAL, b"\x84\x38", b"\x01", flags=FLAGS_QUERY)
        self.send_command(DST_GIMBAL, b"\x04\x39", b"", flags=0x05)

    def gimbal_reverse(self, upside_down: bool) -> bool:
        self.send_command(DST_GIMBAL, b"\x84\x3b", bytes([1 if upside_down else 0]))
        return upside_down

    def gimbal_velocity(self, pitch: float = 0.0, yaw: float = 0.0) -> dict[str, float]:
        # Positive yaw turns right; positive pitch tilts down (negated so +pitch = up).
        p = max(-10.0, min(10.0, float(pitch)))
        y = max(-10.0, min(10.0, float(yaw)))
        payload = struct.pack("<fff", 0.0, -p, y)
        self.send_command(DST_GIMBAL, b"\x84\x64", payload)
        return {"pitch": p, "yaw": y}

    # --- Hardware 3-slot presets ---

    def list_hw_presets(self, force: bool = False) -> list[dict[str, Any]]:
        if self._hw_presets_cache is not None and not force:
            return [dict(p) for p in self._hw_presets_cache]
        out: list[dict[str, Any]] = []
        for slot in range(3):
            res = self.send_query(DST_GIMBAL, b"\x04\x3b", struct.pack("<I", slot), flags=FLAGS_QUERY_SLOT)
            if res and res[0] == FLAGS_RESPONSE:
                name = res[1].rstrip(b"\x00").decode("utf-8", errors="replace") or f"HW Preset {slot + 1}"
                out.append({"slot": slot, "occupied": True, "name": name})
            else:
                out.append({"slot": slot, "occupied": False, "name": ""})
        self._hw_presets_cache = out
        return [dict(p) for p in out]

    def save_hw_preset(self, slot: int, name: str = "") -> dict[str, Any]:
        s = int(slot)
        if s not in (0, 1, 2):
            raise ValueError("Hardware preset slot must be 0, 1, or 2")
        pos = self.send_query(DST_GIMBAL, b"\x04\x66", b"\x01", flags=FLAGS_QUERY)
        if not pos or len(pos[1]) < 12:
            raise UVCError("Failed to read gimbal position for hardware preset")
        ang8, ang10 = struct.unpack_from("<hh", pos[1], 8)
        zf = self.get_zoom_factor() or 1.0
        payload = struct.pack("<Ifffff", s, ang10 * 0.1, ang8 * 0.1, 0.0, float(zf), -1000.0)
        self.send_command(DST_GIMBAL, b"\x44\x39", payload)
        if name:
            nb = name.encode("utf-8")[:24]
            self.send_command(DST_GIMBAL, b"\x84\x3a", struct.pack("<I", s) + nb)
        self._hw_presets_cache = None
        return {"slot": s, "name": name or f"HW Preset {s + 1}", "zoom_factor": zf}

    def recall_hw_preset(self, slot: int) -> dict[str, Any]:
        s = int(slot)
        if s not in (0, 1, 2):
            raise ValueError("Hardware preset slot must be 0, 1, or 2")
        payload = struct.pack("<Iffff", s, 1.0, 1.0, 1.0, 1.0)
        self.send_command(DST_GIMBAL, b"\xc4\x39", payload)
        return {"slot": s, "recalled": True}
