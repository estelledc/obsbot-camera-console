"""Agent-ready JSON CLI for OBSBOT USB PTZ cameras (stdlib only)."""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from .config import QUALITY_PRESETS, load_config, load_presets, save_presets
from .media import MediaManager
from .uvc import OBSBOTUVCController, SCALAR_CONTROLS, UVCError
from .worker import StreamMjpegWorker, list_avfoundation_devices
from .xu import AI_MODE_BY_NAME, OBSBOTVendorController

COMMAND_CATALOG = [
    {"cmd": "commands", "safety": "read", "desc": "List all CLI commands and safety levels"},
    {"cmd": "status", "safety": "read", "desc": "Device connection, PTZ position, and tool paths"},
    {"cmd": "vendor", "safety": "read", "desc": "Read OBSBOT hardware features (AI, gestures, HDR, audio, sleep, firmware)"},
    {"cmd": "devices", "safety": "read", "desc": "List USB and AVFoundation video/audio devices"},
    {"cmd": "controls", "safety": "read", "desc": "Read all UVC control values and min/max/default ranges"},
    {"cmd": "ptz get", "safety": "read", "desc": "Get current pan/tilt angles (deg) and zoom"},
    {"cmd": "ptz move", "safety": "write", "desc": "Move to absolute --pan/--tilt (deg) and/or --zoom"},
    {"cmd": "ptz step", "safety": "write", "desc": "Step relative --dpan/--dtilt (deg) and/or --dzoom"},
    {"cmd": "ptz center", "safety": "write", "desc": "Hardware reset + center gimbal, optional --reset-zoom"},
    {"cmd": "zoom", "safety": "write", "desc": "Set UVC zoom level (0-12)"},
    {"cmd": "zoom-factor", "safety": "write", "desc": "Set precise ISP digital zoom factor (1.0-4.0)"},
    {"cmd": "ai", "safety": "write", "desc": "Set AI tracking mode (off|group|human|hand)"},
    {"cmd": "sleep", "safety": "write", "desc": "Put camera to sleep (on) or wake up (off)"},
    {"cmd": "hdr", "safety": "write", "desc": "Toggle hardware HDR (on|off)"},
    {"cmd": "mirror", "safety": "write", "desc": "Toggle hardware image mirror (on|off)"},
    {"cmd": "light", "safety": "write", "desc": "Set status LED brightness (0=off, 1..3)"},
    {"cmd": "gesture", "safety": "write", "desc": "Toggle gesture controls (--all/--target/--zoom/--dyn-zoom/--flip/--factor)"},
    {"cmd": "audio", "safety": "write", "desc": "Configure hardware audio (--nr/--agc/--sleep-mic/--pickup)"},
    {"cmd": "set", "safety": "write", "desc": "Set any scalar UVC control (e.g. brightness, wb_temp, focus)"},
    {"cmd": "reset-image", "safety": "write", "desc": "Reset image/exposure/focus controls to factory defaults"},
    {"cmd": "hw-preset list|save|goto", "safety": "write", "desc": "Manage camera on-board 3-slot hardware presets (0..2)"},
    {"cmd": "preset list", "safety": "read", "desc": "List saved software presets"},
    {"cmd": "preset save", "safety": "write", "desc": "Save current PTZ position as preset <id>"},
    {"cmd": "preset goto", "safety": "write", "desc": "Move camera to preset <id>"},
    {"cmd": "preset delete", "safety": "destructive", "desc": "Delete saved preset <id>"},
    {"cmd": "snap", "safety": "write", "desc": "Capture a JPEG snapshot into captures/"},
    {"cmd": "rec", "safety": "write", "desc": "Record an MP4 clip into recordings/ for --duration seconds"},
]


def _emit(payload: dict[str, Any], pretty: bool, code: int = 0) -> int:
    text = json.dumps(payload, indent=2 if pretty else None, ensure_ascii=False)
    stream = sys.stdout if code == 0 else sys.stderr
    print(text, file=stream)
    return code


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="obsbotctl", description="JSON CLI for OBSBOT USB PTZ cameras")
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("commands", help="List available commands")
    sub.add_parser("status", help="Show camera status")
    sub.add_parser("vendor", help="Show OBSBOT vendor hardware status (AI/HDR/gestures/audio/sleep)")
    sub.add_parser("devices", help="List USB and AVFoundation devices")
    sub.add_parser("controls", help="Read all UVC controls")
    sub.add_parser("reset-image", help="Reset image controls to defaults")

    p_ptz = sub.add_parser("ptz", help="PTZ gimbal controls")
    ptz_sub = p_ptz.add_subparsers(dest="ptz_cmd", required=True)
    ptz_sub.add_parser("get", help="Get current PTZ position")
    p_mv = ptz_sub.add_parser("move", help="Move to absolute PTZ")
    p_mv.add_argument("--pan", type=float, default=None, help="Pan angle in degrees (-130..130)")
    p_mv.add_argument("--tilt", type=float, default=None, help="Tilt angle in degrees (-90..90)")
    p_mv.add_argument("--zoom", type=int, default=None, help="Zoom level (0..12)")
    p_st = ptz_sub.add_parser("step", help="Step relative PTZ")
    p_st.add_argument("--dpan", type=float, default=0.0, help="Delta pan in degrees")
    p_st.add_argument("--dtilt", type=float, default=0.0, help="Delta tilt in degrees")
    p_st.add_argument("--dzoom", type=int, default=0, help="Delta zoom")
    p_ct = ptz_sub.add_parser("center", help="Center gimbal")
    p_ct.add_argument("--reset-zoom", action="store_true", help="Also reset zoom to 0")

    p_z = sub.add_parser("zoom", help="Set UVC zoom level")
    p_z.add_argument("value", type=int, help="Zoom value (0..12)")

    p_zf = sub.add_parser("zoom-factor", help="Set precise ISP digital zoom (1.0..4.0)")
    p_zf.add_argument("factor", type=float)

    p_ai = sub.add_parser("ai", help="Set AI tracking mode")
    p_ai.add_argument("mode", choices=sorted(AI_MODE_BY_NAME.keys()))

    p_sl = sub.add_parser("sleep", help="Sleep or wake camera")
    p_sl.add_argument("state", choices=["on", "off"])

    p_hdr = sub.add_parser("hdr", help="Toggle HDR")
    p_hdr.add_argument("state", choices=["on", "off"])

    p_mir = sub.add_parser("mirror", help="Toggle image mirror")
    p_mir.add_argument("state", choices=["on", "off"])

    p_lt = sub.add_parser("light", help="Set status LED brightness (0..3)")
    p_lt.add_argument("level", type=int, choices=[0, 1, 2, 3])

    p_g = sub.add_parser("gesture", help="Configure gesture controls")
    p_g.add_argument("--all", choices=["on", "off"], default=None)
    p_g.add_argument("--target", choices=["on", "off"], default=None)
    p_g.add_argument("--zoom", choices=["on", "off"], default=None)
    p_g.add_argument("--dyn-zoom", choices=["on", "off"], default=None)
    p_g.add_argument("--flip", choices=["on", "off"], default=None)
    p_g.add_argument("--factor", type=float, default=None)

    p_au = sub.add_parser("audio", help="Configure hardware audio features")
    p_au.add_argument("--nr", choices=["on", "off"], default=None, help="Noise reduction")
    p_au.add_argument("--agc", choices=["on", "off"], default=None, help="Auto gain control")
    p_au.add_argument("--sleep-mic", choices=["on", "off"], default=None, help="Keep mic active during sleep")
    p_au.add_argument("--pickup", type=int, choices=[0, 1, 2], default=None, help="Pickup distance (0..2)")

    p_hp = sub.add_parser("hw-preset", help="Manage camera on-board 3-slot hardware presets")
    hp_sub = p_hp.add_subparsers(dest="hp_cmd", required=True)
    hp_sub.add_parser("list", help="List hardware presets (0..2)")
    p_hps = hp_sub.add_parser("save", help="Save current gimbal+zoom to hardware slot (0..2)")
    p_hps.add_argument("slot", type=int, choices=[0, 1, 2])
    p_hps.add_argument("--name", default="")
    p_hpg = hp_sub.add_parser("goto", help="Recall hardware preset slot (0..2)")
    p_hpg.add_argument("slot", type=int, choices=[0, 1, 2])

    p_set = sub.add_parser("set", help="Set a scalar UVC control")
    p_set.add_argument("name", choices=sorted(SCALAR_CONTROLS.keys()))
    p_set.add_argument("value", type=int)

    p_pre = sub.add_parser("preset", help="Manage software presets")
    pre_sub = p_pre.add_subparsers(dest="preset_cmd", required=True)
    pre_sub.add_parser("list", help="List presets")
    p_ps = pre_sub.add_parser("save", help="Save current PTZ as preset")
    p_ps.add_argument("id")
    p_ps.add_argument("--name", default="")
    p_pg = pre_sub.add_parser("goto", help="Move to preset")
    p_pg.add_argument("id")
    p_pd = pre_sub.add_parser("delete", help="Delete preset")
    p_pd.add_argument("id")

    p_snap = sub.add_parser("snap", help="Take a JPEG snapshot")
    p_snap.add_argument("--label", default="cli")

    p_rec = sub.add_parser("rec", help="Record an MP4 clip")
    p_rec.add_argument("--duration", type=float, default=5.0, help="Duration in seconds")
    p_rec.add_argument("--no-audio", action="store_true", help="Disable microphone audio")
    p_rec.add_argument("--label", default="cli")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pretty = bool(args.pretty)

    if args.command == "commands":
        return _emit({"ok": True, "commands": COMMAND_CATALOG, "controls": sorted(SCALAR_CONTROLS.keys())}, pretty)

    cfg = load_config()
    uvc = OBSBOTUVCController(vid=cfg.vid, pid=cfg.pid, libusb_path=cfg.resolved_libusb())
    xu = OBSBOTVendorController(uvc)
    try:
        if args.command == "status":
            return _emit({
                "ok": True,
                "device": uvc.probe_device_info(),
                "ffmpeg": cfg.resolved_ffmpeg(),
                "qualities": list(QUALITY_PRESETS.keys()),
            }, pretty)

        if args.command == "vendor":
            return _emit({"ok": True, "vendor": xu.get_status(), "hw_presets": xu.list_hw_presets()}, pretty)

        if args.command == "devices":
            return _emit({
                "ok": True,
                "usb": uvc.probe_device_info(),
                "avfoundation": list_avfoundation_devices(cfg.resolved_ffmpeg()),
            }, pretty)

        if args.command == "controls":
            return _emit({"ok": True, "controls": uvc.get_all_controls()}, pretty)

        if args.command == "reset-image":
            return _emit({"ok": True, "reset": uvc.reset_image_defaults()}, pretty)

        if args.command == "ptz":
            if args.ptz_cmd == "get":
                return _emit({"ok": True, "ptz": uvc.get_ptz()}, pretty)
            if args.ptz_cmd == "move":
                return _emit({"ok": True, "ptz": uvc.set_ptz(args.pan, args.tilt, args.zoom)}, pretty)
            if args.ptz_cmd == "step":
                return _emit({"ok": True, "ptz": uvc.step_ptz(args.dpan, args.dtilt, args.dzoom)}, pretty)
            if args.ptz_cmd == "center":
                try:
                    xu.gimbal_reset()
                    if args.reset_zoom:
                        xu.set_isp_zoom(1.0)
                except UVCError:
                    pass
                return _emit({"ok": True, "ptz": uvc.center(reset_zoom=args.reset_zoom)}, pretty)

        if args.command == "zoom":
            return _emit({"ok": True, "ptz": uvc.set_ptz(zoom=args.value)}, pretty)

        if args.command == "zoom-factor":
            return _emit({"ok": True, "zoom_factor": xu.set_isp_zoom(args.factor)}, pretty)

        if args.command == "ai":
            return _emit({"ok": True, "ai_mode": xu.set_ai_mode(args.mode)}, pretty)

        if args.command == "sleep":
            return _emit({"ok": True, "sleep": xu.set_sleep(args.state == "on")}, pretty)

        if args.command == "hdr":
            return _emit({"ok": True, "hdr": xu.set_hdr(args.state == "on")}, pretty)

        if args.command == "mirror":
            return _emit({"ok": True, "mirror": xu.set_mirror(args.state == "on")}, pretty)

        if args.command == "light":
            return _emit({"ok": True, "status_light": xu.set_status_light(args.level)}, pretty)

        if args.command == "gesture":
            b = lambda x: None if x is None else (x == "on")
            res = xu.set_gestures(
                locked_target=b(args.target),
                zoom=b(args.zoom),
                dynamic_zoom=b(args.dyn_zoom),
                direction_flip=b(args.flip),
                zoom_factor=args.factor,
                all_enabled=b(args.all),
            )
            return _emit({"ok": True, "gestures": res}, pretty)

        if args.command == "audio":
            applied: dict[str, Any] = {}
            if args.nr is not None:
                applied["noise_reduction"] = xu.set_noise_reduction(args.nr == "on")
            if args.agc is not None:
                applied["auto_gain"] = xu.set_auto_gain(args.agc == "on")
            if args.sleep_mic is not None:
                applied["mic_during_sleep"] = xu.set_mic_during_sleep(args.sleep_mic == "on")
            if args.pickup is not None:
                applied["pickup_distance"] = xu.set_pickup_distance(args.pickup)
            return _emit({"ok": True, "audio": applied}, pretty)

        if args.command == "hw-preset":
            if args.hp_cmd == "list":
                return _emit({"ok": True, "hw_presets": xu.list_hw_presets()}, pretty)
            if args.hp_cmd == "save":
                return _emit({"ok": True, "saved": xu.save_hw_preset(args.slot, args.name)}, pretty)
            if args.hp_cmd == "goto":
                return _emit({"ok": True, "recalled": xu.recall_hw_preset(args.slot)}, pretty)

        if args.command == "set":
            val = uvc.set_control(args.name, args.value)
            return _emit({"ok": True, "name": args.name, "value": val}, pretty)

        if args.command == "preset":
            presets = load_presets()
            if args.preset_cmd == "list":
                return _emit({"ok": True, "presets": presets}, pretty)
            if args.preset_cmd == "save":
                ptz = uvc.get_ptz()
                presets[args.id] = {
                    "id": args.id,
                    "name": args.name or f"Preset {args.id}",
                    "pan_deg": ptz["pan_deg"],
                    "tilt_deg": ptz["tilt_deg"],
                    "zoom": ptz["zoom"],
                }
                save_presets(presets)
                return _emit({"ok": True, "preset": presets[args.id]}, pretty)
            if args.preset_cmd == "goto":
                if args.id not in presets:
                    return _emit({"ok": False, "error": f"Preset '{args.id}' not found"}, pretty, code=1)
                p = presets[args.id]
                ptz = uvc.set_ptz(pan_deg=p["pan_deg"], tilt_deg=p["tilt_deg"], zoom=p["zoom"])
                return _emit({"ok": True, "preset": p, "ptz": ptz}, pretty)
            if args.preset_cmd == "delete":
                if args.id not in presets:
                    return _emit({"ok": False, "error": f"Preset '{args.id}' not found"}, pretty, code=1)
                del presets[args.id]
                save_presets(presets)
                return _emit({"ok": True, "deleted": args.id}, pretty)

        if args.command == "snap":
            worker = StreamMjpegWorker(cfg)
            media = MediaManager(cfg, worker)
            try:
                item = media.save_snapshot(label=args.label)
                return _emit({"ok": True, "capture": item}, pretty)
            finally:
                worker.stop()

        if args.command == "rec":
            worker = StreamMjpegWorker(cfg)
            media = MediaManager(cfg, worker)
            media.start_recording(with_audio=not args.no_audio, label=args.label)
            time.sleep(max(0.5, args.duration))
            res = media.stop_recording()
            return _emit({"ok": True, "recording": res}, pretty)

        return _emit({"ok": False, "error": f"Unknown command: {args.command}"}, pretty, code=2)
    except (UVCError, RuntimeError, ValueError) as exc:
        return _emit({"ok": False, "error": str(exc)}, pretty, code=1)
    finally:
        uvc.close()
