"""Threaded local HTTP server and REST API for OBSBOT Camera Console."""

from __future__ import annotations

import json
import mimetypes
import os
import re
import signal
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import (
    PROJECT_ROOT,
    QUALITY_PRESETS,
    ConsoleConfig,
    load_config,
    load_presets,
    save_config,
    save_presets,
)
from .media import MediaManager
from .uvc import OBSBOTUVCController, UVCError
from .worker import StreamMjpegWorker, list_avfoundation_devices
from .xu import OBSBOTVendorController


class ConsoleState:
    def __init__(self, cfg: ConsoleConfig):
        self.cfg = cfg
        self.uvc = OBSBOTUVCController(vid=cfg.vid, pid=cfg.pid, libusb_path=cfg.resolved_libusb())
        self.xu = OBSBOTVendorController(self.uvc)
        self.worker = StreamMjpegWorker(cfg)
        self.media = MediaManager(cfg, self.worker)

    def shutdown(self) -> None:
        self.media.stop_recording()
        self.worker.stop()
        self.uvc.close()


class ConsoleHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], state: ConsoleState):
        super().__init__(server_address, handler_cls)
        self.state = state


class ConsoleHandler(BaseHTTPRequestHandler):
    server: ConsoleHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[http] {self.address_string()} - {format % args}\n")

    @property
    def st(self) -> ConsoleState:
        return self.server.state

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

    def _serve_mjpeg(self) -> None:
        self.st.worker.subscribe()
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.end_headers()
            seq = 0
            while True:
                next_seq, frame = self.st.worker.wait_next_frame(seq, timeout=5.0)
                if not frame or next_seq <= seq:
                    st = self.st.worker.status()
                    if not st["running"] and not st.get("restarting"):
                        break
                    continue
                seq = next_seq
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                )
                try:
                    self.wfile.write(header)
                    self.wfile.write(frame)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    break
        finally:
            self.st.worker.unsubscribe()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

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

            if path == "/stream.mjpg":
                self._serve_mjpeg()
                return

            if path == "/api/status":
                info = self.st.uvc.probe_device_info()
                info["sleeping"] = self.st.xu.is_sleeping() if info.get("connected") else None
                self._send_json({
                    "ok": True,
                    "device": info,
                    "stream": self.st.worker.status(),
                    "recording": self.st.media.recording_status(),
                    "qualities": QUALITY_PRESETS,
                    "config": {
                        "quality": self.st.cfg.quality,
                        "mjpeg_quality": self.st.cfg.mjpeg_quality,
                        "ffmpeg": self.st.cfg.resolved_ffmpeg(),
                        "libusb": self.st.cfg.resolved_libusb(),
                    },
                })
                return

            if path == "/api/devices":
                devs = list_avfoundation_devices(self.st.cfg.resolved_ffmpeg())
                self._send_json({
                    "ok": True,
                    "usb": self.st.uvc.probe_device_info(),
                    "avfoundation": devs,
                })
                return

            if path == "/api/ptz":
                self._send_json({"ok": True, "ptz": self.st.uvc.get_ptz()})
                return

            if path == "/api/controls":
                self._send_json({"ok": True, "controls": self.st.uvc.get_all_controls()})
                return

            if path == "/api/vendor/status":
                self._send_json({
                    "ok": True,
                    "vendor": self.st.xu.get_status(),
                    "hw_presets": self.st.xu.list_hw_presets(),
                })
                return

            if path == "/api/hw-presets":
                self._send_json({"ok": True, "hw_presets": self.st.xu.list_hw_presets()})
                return

            if path == "/api/presets":
                self._send_json({"ok": True, "presets": load_presets()})
                return

            if path == "/api/captures":
                self._send_json({
                    "ok": True,
                    "items": self.st.media.list_files(self.st.media.captures_dir, ".jpg"),
                })
                return

            if path == "/api/recordings":
                self._send_json({
                    "ok": True,
                    "status": self.st.media.recording_status(),
                    "items": self.st.media.list_files(self.st.media.recordings_dir, ".mp4"),
                })
                return

            if path.startswith("/captures/"):
                name = urllib.parse.unquote(path[len("/captures/"):])
                if "/" in name or "\\" in name or name.startswith("."):
                    self._send_json({"ok": False, "error": "Invalid filename"}, 400)
                    return
                self._serve_file_with_range(self.st.media.captures_dir / name)
                return

            if path.startswith("/recordings/"):
                name = urllib.parse.unquote(path[len("/recordings/"):])
                if "/" in name or "\\" in name or name.startswith("."):
                    self._send_json({"ok": False, "error": "Invalid filename"}, 400)
                    return
                self._serve_file_with_range(self.st.media.recordings_dir / name)
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, 404)
        except (UVCError, ValueError, RuntimeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json()

            if path == "/api/ptz/move":
                self.st.xu.ensure_awake()
                ptz = self.st.uvc.set_ptz(
                    pan_deg=body.get("pan_deg"),
                    tilt_deg=body.get("tilt_deg"),
                    zoom=body.get("zoom"),
                )
                self._send_json({"ok": True, "ptz": ptz})
                return

            if path == "/api/ptz/step":
                self.st.xu.ensure_awake()
                ptz = self.st.uvc.step_ptz(
                    dpan_deg=float(body.get("dpan_deg") or 0.0),
                    dtilt_deg=float(body.get("dtilt_deg") or 0.0),
                    dzoom=int(body.get("dzoom") or 0),
                )
                self._send_json({"ok": True, "ptz": ptz})
                return

            if path == "/api/ptz/center":
                self.st.xu.ensure_awake()
                reset_zoom = bool(body.get("reset_zoom", False))
                try:
                    self.st.xu.gimbal_reset()
                    if reset_zoom:
                        self.st.xu.set_isp_zoom(1.0)
                except UVCError:
                    pass
                ptz = self.st.uvc.center(reset_zoom=reset_zoom)
                self._send_json({"ok": True, "ptz": ptz})
                return

            if path == "/api/ptz/velocity":
                res = self.st.xu.gimbal_velocity(
                    pitch=float(body.get("pitch") or 0.0),
                    yaw=float(body.get("yaw") or 0.0),
                )
                self._send_json({"ok": True, "velocity": res})
                return

            if path == "/api/vendor/set":
                applied: dict[str, Any] = {}
                if "ai_mode" in body:
                    applied["ai_mode"] = self.st.xu.set_ai_mode(body["ai_mode"])
                if "sleep" in body:
                    applied["sleep"] = self.st.xu.set_sleep(bool(body["sleep"]))
                if "hdr" in body:
                    applied["hdr"] = self.st.xu.set_hdr(bool(body["hdr"]))
                if "mirror" in body:
                    applied["mirror"] = self.st.xu.set_mirror(bool(body["mirror"]))
                if "face_ae" in body:
                    applied["face_ae"] = self.st.xu.set_face_ae(bool(body["face_ae"]))
                if "face_af" in body:
                    applied["face_af"] = self.st.xu.set_face_af(bool(body["face_af"]))
                if "noise_reduction" in body:
                    applied["noise_reduction"] = self.st.xu.set_noise_reduction(bool(body["noise_reduction"]))
                if "auto_gain" in body:
                    applied["auto_gain"] = self.st.xu.set_auto_gain(bool(body["auto_gain"]))
                if "mic_during_sleep" in body:
                    applied["mic_during_sleep"] = self.st.xu.set_mic_during_sleep(bool(body["mic_during_sleep"]))
                if "pickup_distance" in body:
                    applied["pickup_distance"] = self.st.xu.set_pickup_distance(int(body["pickup_distance"]))
                if "status_light" in body:
                    applied["status_light"] = self.st.xu.set_status_light(int(body["status_light"]))
                if "auto_sleep_enabled" in body or "auto_sleep_sec" in body:
                    cur = self.st.xu.get_status()
                    en = bool(body.get("auto_sleep_enabled", cur["auto_sleep_enabled"]))
                    sec = int(body.get("auto_sleep_sec", cur["auto_sleep_sec"] or 120))
                    applied.update(self.st.xu.set_auto_sleep(en, sec))
                if "zoom_factor" in body:
                    applied["zoom_factor"] = self.st.xu.set_isp_zoom(float(body["zoom_factor"]))
                if "gimbal_reverse" in body:
                    applied["gimbal_reverse"] = self.st.xu.gimbal_reverse(bool(body["gimbal_reverse"]))
                g_keys = ("gesture_all", "gesture_locked_target", "gesture_zoom", "gesture_dynamic_zoom", "gesture_direction_flip", "gesture_zoom_factor")
                if any(k in body for k in g_keys):
                    applied["gestures"] = self.st.xu.set_gestures(
                        locked_target=body.get("gesture_locked_target"),
                        zoom=body.get("gesture_zoom"),
                        dynamic_zoom=body.get("gesture_dynamic_zoom"),
                        direction_flip=body.get("gesture_direction_flip"),
                        zoom_factor=body.get("gesture_zoom_factor"),
                        all_enabled=body.get("gesture_all"),
                    )
                self._send_json({"ok": True, "applied": applied, "vendor": self.st.xu.get_status()})
                return

            if path == "/api/hw-presets/save":
                res = self.st.xu.save_hw_preset(int(body["slot"]), str(body.get("name") or ""))
                self._send_json({"ok": True, "saved": res, "hw_presets": self.st.xu.list_hw_presets()})
                return

            if path == "/api/hw-presets/recall":
                self.st.xu.ensure_awake()
                res = self.st.xu.recall_hw_preset(int(body["slot"]))
                self._send_json({"ok": True, "recalled": res})
                return

            if path == "/api/control":
                if "controls" in body and isinstance(body["controls"], dict):
                    applied = {k: self.st.uvc.set_control(k, v) for k, v in body["controls"].items()}
                    self._send_json({"ok": True, "applied": applied})
                    return
                name = body.get("name")
                if not name or "value" not in body:
                    self._send_json({"ok": False, "error": "Provide name and value"}, 400)
                    return
                val = self.st.uvc.set_control(str(name), body["value"])
                self._send_json({"ok": True, "name": name, "value": val})
                return

            if path == "/api/controls/reset":
                res = self.st.uvc.reset_image_defaults()
                self._send_json({"ok": True, "reset": res, "controls": self.st.uvc.get_all_controls()})
                return

            if path == "/api/presets/save":
                pid = str(body.get("id") or "").strip()
                if not pid:
                    self._send_json({"ok": False, "error": "Preset id is required"}, 400)
                    return
                ptz = self.st.uvc.get_ptz()
                presets = load_presets()
                presets[pid] = {
                    "id": pid,
                    "name": str(body.get("name") or f"Preset {pid}").strip(),
                    "pan_deg": ptz["pan_deg"],
                    "tilt_deg": ptz["tilt_deg"],
                    "zoom": ptz["zoom"],
                }
                save_presets(presets)
                self._send_json({"ok": True, "preset": presets[pid], "presets": presets})
                return

            if path == "/api/presets/goto":
                pid = str(body.get("id") or "").strip()
                presets = load_presets()
                if pid not in presets:
                    self._send_json({"ok": False, "error": f"Preset '{pid}' not found"}, 404)
                    return
                p = presets[pid]
                self.st.xu.ensure_awake()
                ptz = self.st.uvc.set_ptz(pan_deg=p["pan_deg"], tilt_deg=p["tilt_deg"], zoom=p["zoom"])
                self._send_json({"ok": True, "preset": p, "ptz": ptz})
                return

            if path == "/api/stream/quality":
                q = body.get("quality")
                if q and q in QUALITY_PRESETS:
                    self.st.cfg.quality = q
                if body.get("mjpeg_quality") is not None:
                    self.st.cfg.mjpeg_quality = max(1, min(15, int(body["mjpeg_quality"])))
                save_config(self.st.cfg)
                if self.st.worker.status()["running"]:
                    self.st.worker.restart()
                self._send_json({"ok": True, "stream": self.st.worker.status()})
                return

            if path == "/api/stream/stop":
                self.st.worker.stop()
                self._send_json({"ok": True, "stream": self.st.worker.status()})
                return

            if path == "/api/snapshot":
                item = self.st.media.save_snapshot(label=str(body.get("label") or "snap"))
                self._send_json({"ok": True, "capture": item})
                return

            if path == "/api/record/start":
                st = self.st.media.start_recording(
                    with_audio=bool(body.get("with_audio", True)),
                    label=str(body.get("label") or "rec"),
                )
                self._send_json({"ok": True, "recording": st})
                return

            if path == "/api/record/stop":
                st = self.st.media.stop_recording()
                self._send_json({"ok": True, "recording": st})
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, 404)
        except (UVCError, ValueError, RuntimeError) as exc:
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
                ok = self.st.media.delete_file(self.st.media.captures_dir, name)
                self._send_json({"ok": ok, "deleted": name}, 200 if ok else 404)
                return

            if path.startswith("/api/recordings/"):
                name = urllib.parse.unquote(path[len("/api/recordings/"):])
                ok = self.st.media.delete_file(self.st.media.recordings_dir, name)
                self._send_json({"ok": ok, "deleted": name}, 200 if ok else 404)
                return

            self._send_json({"ok": False, "error": f"Not found: {path}"}, 404)
        except (ValueError, RuntimeError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)


def main() -> int:
    cfg = load_config()
    state = ConsoleState(cfg)
    httpd = ConsoleHTTPServer((cfg.listen_host, cfg.listen_port), ConsoleHandler, state)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        state.shutdown()
        os._exit(0)

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    url = f"http://{cfg.listen_host}:{cfg.listen_port}"
    print(f"OBSBOT Camera Console listening on {url}", flush=True)
    print(f"  ffmpeg : {cfg.resolved_ffmpeg()}", flush=True)
    print(f"  libusb : {cfg.resolved_libusb()}", flush=True)
    try:
        httpd.serve_forever()
    finally:
        state.shutdown()
    return 0
