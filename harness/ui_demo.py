"""The operator console on realistic fake data, for looking at the UI and taking screenshots.

Starts a real Osprey web server over a fake G5 PTZ (four presets, a patrol, health checks, log lines) and a stub
Assist service (suggestions with before and after frames, capabilities, insights, a Survey map). Nothing talks to
a camera. A development tool: it is not shipped in the wheel or the image.

    pip install -e . pillow
    python3 harness/ui_demo.py --port 8000          # then open http://127.0.0.1:8000/
    python3 harness/ui_demo.py --port 8000 --no-assist
    python3 harness/ui_demo.py --port 8000 --setup   # the first-run wizard: open /setup?token=demo

The picture is drawn with Pillow, so the console shows a street scene instead of an empty box.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import logging
import math
import random
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageDraw, ImageFilter

from osprey import adoption, assist_scope, onvif
from osprey.logbuffer import LogBuffer
from osprey.model import AxisRange, Camera, Position, Preset
from osprey.sentry_manager import SentryManager
from osprey.sentry_runtime import MovementGate, SentryConfig

NOW = time.time()
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")  # 1x1 transparent
VIEWS = {  # name -> (pan offset 0..1 across the scene, glare, blur)
    "Gate": (0.15, 0.0, 0.0),
    "Driveway": (0.5, 0.35, 0.0),
    "Porch": (0.8, 0.0, 0.0),
    "Street": (0.35, 0.0, 1.6),
}


def scene(view: float = 0.5, glare: float = 0.0, blur: float = 0.0, size: tuple[int, int] = (960, 540),
          night: bool = False) -> bytes:
    """A made-up front yard: sky, hedge, house, driveway, gate. ``view`` pans across it."""
    wide = Image.new("RGB", (size[0] * 2, size[1]), (0, 0, 0))
    d = ImageDraw.Draw(wide)
    w, h = wide.size
    sky = (18, 24, 44) if night else (150, 190, 225)
    d.rectangle((0, 0, w, h * 0.45), fill=sky)
    d.rectangle((0, h * 0.45, w, h), fill=(60, 74, 62) if night else (96, 128, 84))
    d.polygon([(w * 0.3, h), (w * 0.52, h * 0.5), (w * 0.62, h * 0.5), (w * 0.62, h)], fill=(70, 70, 76))  # drive
    d.rectangle((w * 0.62, h * 0.18, w * 0.95, h * 0.62), fill=(176, 150, 124) if not night else (60, 52, 46))  # house
    d.polygon([(w * 0.6, h * 0.18), (w * 0.785, h * 0.04), (w * 0.97, h * 0.18)], fill=(94, 58, 50))
    d.rectangle((w * 0.74, h * 0.38, w * 0.80, h * 0.62), fill=(60, 40, 30))  # door
    d.rectangle((w * 0.66, h * 0.3, w * 0.71, h * 0.42), fill=(240, 220, 150) if night else (110, 140, 170))
    d.rectangle((0, h * 0.4, w * 0.3, h * 0.62), fill=(40, 90, 50))  # hedge
    d.rectangle((w * 0.08, h * 0.36, w * 0.28, h * 0.62), outline=(200, 200, 205), width=6)  # gate
    for x in range(int(w * 0.08), int(w * 0.28), 22):
        d.line((x, h * 0.36, x, h * 0.62), fill=(200, 200, 205), width=3)
    d.rectangle((0, h * 0.86, w, h), fill=(52, 52, 56))  # street
    d.rectangle((w * 0.1, h * 0.7, w * 0.2, h * 0.8), fill=(150, 40, 40))  # a parked car
    rng = random.Random(4)
    for _ in range(90):  # foliage texture
        x, y = rng.randrange(w), rng.randrange(int(h * 0.3), int(h * 0.5))
        d.ellipse((x, y, x + 24, y + 24), fill=(30 + rng.randrange(30), 90 + rng.randrange(40), 40))
    if glare:
        glow = Image.new("RGB", wide.size, (0, 0, 0))
        ImageDraw.Draw(glow).ellipse((w * 0.5, h * 0.05, w * 0.7, h * 0.35), fill=(255, 250, 220))
        glow = glow.filter(ImageFilter.GaussianBlur(70))
        wide = Image.blend(wide, Image.eval(glow, lambda v: min(255, v + 0)), min(0.9, glare))
    left = int(view * (w - size[0]))
    out = wide.crop((left, 0, left + size[0], size[1]))
    if blur:
        out = out.filter(ImageFilter.GaussianBlur(blur * 3))
    buffer = io.BytesIO()
    out.save(buffer, "JPEG", quality=84)
    return buffer.getvalue()


def a_camera(name: str, mac: str) -> Camera:
    camera = Camera(mac=mac, model="UVC G5 PTZ", firmware="5.5.13", name=name, adopted=True, tracks=adoption.track_defaults())
    camera.pan_range, camera.tilt_range, camera.zoom_range = AxisRange(500, 35500), AxisRange(8000, 18000), AxisRange(0, 730)
    for index, (view, (pan, _g, _b)) in enumerate(VIEWS.items(), start=1):
        camera.presets[index] = Preset(index, view, Position(int(500 + pan * 35000), 13000 - index * 300, 120 * index, 231))
    camera.motion.update(Position(pan=9000, tilt=13000, zoom=365, focus=231), activity=0)
    camera.motion.connect()
    return camera


# ------------------------------------------------------------------ the stub Assist service

def decisions() -> list[dict[str, Any]]:
    day = 86400
    return [
        {"id": 12, "ts": NOW - 600, "problem": "glare", "preset": "Driveway", "scene": "Day", "confidence": 0.82, "source": "rules",
         "summary": "Sun glare covers the top of the Driveway view and hides the car port.", "change": "exposure -1, hdr 2",
         "expect": "Less glare in the top third without losing the shadows.", "status": "pending",
         "before_frame": "d12b", "after_frame": "d12a", "glare_map": [min(9, int(9 * math.exp(-((i % 12 - 8) ** 2 + (i // 12 - 1) ** 2) / 9))) for i in range(96)],
         "warning": "Changes the picture Frigate sees. Frigate zones may need a look afterwards."},
        {"id": 11, "ts": NOW - 5 * 3600, "problem": "blur", "preset": "Street", "scene": "Day", "confidence": 0.74, "source": "model_json",
         "summary": "The Street view is soft; the tree line sharpness fell from 41 to 18.", "change": "touch focus on the tree line",
         "expect": "Autofocus re-seeks on the tree line.", "status": "pending", "before_frame": "d11b", "after_frame": None},
        {"id": 10, "ts": NOW - day, "problem": "over", "preset": "Porch", "scene": "Day", "confidence": 0.9, "source": "rules", "summary": "Porch is too bright at noon.",
         "change": "exposure -1", "expect": "A calmer picture.", "status": "kept", "before_frame": "d12b", "after_frame": "d12a",
         "outcome": {"verdict": "better", "target_before": "0.71", "target_after": "0.52"}},
        {"id": 9, "ts": NOW - 2 * day, "problem": "noise", "preset": "Gate", "scene": "Night", "confidence": 0.6, "source": "rules", "summary": "Noisy at night.",
         "change": "gain -2", "expect": "Cleaner night picture.", "status": "reverted", "reason": "The picture looked worse after the change.",
         "before_frame": "d12b", "after_frame": "d12a", "outcome": {"verdict": "worse", "target_before": "0.3", "target_after": "0.4"}},
        {"id": 8, "ts": NOW - 3 * day, "problem": "glare", "preset": "Driveway", "scene": "Day", "confidence": 0.7, "source": "rules", "summary": "Glare.",
         "change": "exposure -1", "expect": "Less glare.", "status": "rejected", "reason": "Not a problem"},
    ]


def insights(days: int, camera_name: str) -> dict[str, Any]:
    n = {1: 24, 7: 42, 30: 60}.get(days, 42)
    rng = random.Random(days)

    def line(base: float, drift: float, gap: bool = False) -> list[float | None]:
        out: list[float | None] = [max(0.0, base + drift * i / n + rng.uniform(-3, 3) * (0.02 if base < 1 else 1)) for i in range(n)]
        if gap:
            for i in range(n // 2, n // 2 + 4):
                out[i] = None
        return out
    sharp = {"Gate": line(54, 4), "Driveway": line(47, -2, True), "Porch": line(61, 1), "Street": line(46, -30)}
    glare = {"Gate": line(0.02, 0.01), "Driveway": line(0.18, 0.25), "Porch": line(0.04, 0), "Street": line(0.03, 0)}
    shares = {"Gate": 0.33, "Driveway": 0.31, "Porch": 0.2, "Street": 0.16}
    return {"presets": [{"preset": k, "share": shares[k], "samples": int(shares[k] * 400), "sharp": sharp[k], "glare": glare[k]} for k in shares],
            "patrol": [{"point": p, "visits": v, "seconds": s, "series": line(s / n, 0)} for p, v, s in
                       (("Gate", 62, 3720), ("Driveway", 61, 5490), ("Porch", 60, 1800))],
            "model": {"calls": 87, "cost": 0.412, "by_task": [
                {"task": "label_regions", "model": "gemini-2.5-flash", "calls": 12, "cost": 0.19, "ms": 4200},
                {"task": "judge_frame", "model": "gemini-2.5-flash-lite", "calls": 75, "cost": 0.222, "ms": 1130}],
                "by_day": [{"day": time.strftime("%Y-%m-%d", time.gmtime(NOW - i * 86400)), "calls": 12 - i, "cost": 0.06, "errors": 1 if i == 2 else 0} for i in range(4)]},
            "decisions": {"kept": 9, "reverted": 2, "rejected": 3, "pending": 2}}


def survey_map() -> dict[str, Any]:
    regions = [{"id": i, "label": label, "area": area, "interest": interest, "center": [az, el]} for i, (label, area, interest, az, el) in enumerate((
        ("gate", 900, 0.9, -40, -4), ("driveway", 2500, 0.8, 0, -12), ("door", 700, 0.95, 35, -2), ("yard", 3000, 0.3, -10, -18),
        ("sky", 4000, 0.1, 0, 22), ("street", 2200, 0.6, 5, -26), ("foliage", 1500, 0.2, -50, 8)))]
    steps = [{"name": "Gate", "az": -40, "el": -4}, {"name": "Driveway", "az": 0, "el": -12}, {"name": "Door", "az": 35, "el": -2}]
    props = [
        {"id": 31, "type": "preset", "action": "create", "name": "Door", "az": 35, "el": -2, "status": "pending", "reason": "Highest interest region without a preset.", "label": "door", "interest": 0.95, "zoom": 0.4},
        {"id": 32, "type": "night", "name": "Driveway night", "az": 0, "el": -12, "status": "pending", "reason": "Streetlight glare in the day view.", "glare_before": 0.31, "glare_after": 0.08},
        {"id": 33, "type": "route", "name": "", "status": "pending", "reason": "Adds the Door to the patrol.", "policy": "merge", "stops": steps,
         "points": [{"name": s["name"], "dwell_sec": 45} for s in steps], "new": ["Door"], "enable": False}]
    return {"id": 4, "size": [1600, 420], "extent": [-70, -32, 70, 30], "geometry": {"pan_deg": 140, "tilt_deg": 62}, "regions": regions,
            "proposals": props, "changes": [{"change": "new_object", "score": 0.7, "az": -30, "el": -16}], "coverage": 0.93,
            "seams": {"mean": 0.88}, "used_model": True}


class Assist(BaseHTTPRequestHandler):
    state: dict[str, Any] = {}

    def log_message(self, *_a: Any) -> None:
        pass

    def _send(self, body: bytes, kind: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, body: object) -> None:
        self._send(json.dumps(body).encode())

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        s = self.state
        if url.path.startswith("/frames/"):
            name = url.path.split("/")[-1].removesuffix(".jpg")
            glare, blur = {"d12b": (0.75, 0), "d12a": (0.2, 0), "d11b": (0, 1.8)}.get(name, (0, 0))
            self._send(scene(0.5 if name.startswith("d12") else 0.35, glare, blur, (640, 360)), "image/jpeg")
        elif url.path.startswith("/survey/panorama.jpg"):
            self._send(scene(0.5, size=(1600, 420)), "image/jpeg")
        elif url.path.startswith("/survey/overlay.png"):
            self._send(PNG, "image/png")
        elif url.path.endswith("preview.jpg"):
            self._send(scene(0.6, size=(480, 270)), "image/jpeg")
        elif url.path == "/survey/status":
            self._json({"busy": False, "first_run": False, "mode": s["survey_mode"], "maps": {"day": {"id": 4, "ts": NOW - 3 * 86400}},
                        "run": {"status": "ready", "kind": "day", "ts": NOW - 3 * 86400, "done": 48, "total": 48},
                        "pending": 3, "can_revert": False, "schedule": {"day": "Sunday 03:00", "night": None}})
        elif url.path == "/survey/map":
            self._json(survey_map())
        elif url.path == "/privacy":
            self._json({"offer": None})
        elif url.path == "/decisions":
            wanted = query.get("status", ["all"])[0]
            self._json({"decisions": [d for d in s["decisions"] if wanted == "all" or d["status"] == wanted]})
        elif url.path == "/insights":
            self._json(insights(int(query.get("days", ["7"])[0]), "front gate"))
        else:
            self._json({"enabled": s["enabled"], "paused": False, "implemented": ["quality", "survey", "patrol"],
                        "capabilities": s["caps"], "budgets": {"moves": {"used": 2, "limit": 6}, "isp_writes": {"used": 1, "limit": 12},
                        "trials": {"used": 1, "limit": 4}, "model_calls": {"used": 31, "limit": 240}}, "models": {"calls_today": 31, "left": 209}})

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        s = self.state
        parts = urlsplit(self.path).path.strip("/").split("/")
        if parts[0] == "decisions" and len(parts) == 3:
            for d in s["decisions"]:
                if d["id"] == int(parts[1]):
                    d["status"] = {"approve": "applied", "reject": "rejected", "snooze": "snoozed", "undo": "reverted"}[parts[2]]
        elif parts[0] == "settings":
            s["enabled"] = body.get("enabled", s["enabled"])
            for key, value in (body.get("capabilities") or {}).items():
                (s["caps"].setdefault(key, {})).update(value)
                if key == "survey":
                    s["survey_mode"] = value.get("mode", s["survey_mode"])
        self._json({"ok": True})

    def do_DELETE(self) -> None:  # noqa: N802
        self._json({"ok": True})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-assist", action="store_true", help="run without the Assist stub (no Assist tabs)")
    parser.add_argument("--setup", action="store_true", help="start in first-run setup mode (open /setup?token=demo)")
    parser.add_argument("--night", action="store_true", help="draw the picture as night")
    args = parser.parse_args()

    logs = LogBuffer()
    logging.getLogger().addHandler(logs)
    logging.getLogger().setLevel(logging.INFO)
    camera = a_camera("Front gate", "AABBCCDDEEFF")
    state: dict[str, Any] = {"image": scene(0.5, night=args.night)}

    backend = onvif.Backend(
        camera=lambda: camera, stream_uri=lambda t: f"rtsp://192.0.2.10:8554/{t}", snapshot_uri=lambda t: f"http://192.0.2.10:8000/snapshot/{t}",
        snapshot=lambda: state["image"], move_absolute=lambda p, s: True, goto_preset=lambda i, s: True,
        set_preset=lambda name, index: index or 7, remove_preset=lambda i: True,
        telemetry=lambda: {"video1": {"rate_bps": 1_000_000.0, "series": [1.0, 4.0, 2.0, 8.0], "bytes_in": 5_000_000, "frames": 300,
                                      "keyframes": 6, "subscribers": 1, "playable": True}})
    service = onvif.Services(backend, host="192.0.2.10", port=8000, auth=onvif.AdminAuth(allow_anonymous=True), logs=logs)
    manager = SentryManager(goto_preset=lambda c, n, s: True, tracking_active=lambda c, h: False, camera_idle=lambda c: True,
                            gate=MovementGate(), preset_names=lambda c: [p.name for p in camera.presets.values()])
    manager.configure(camera.mac, SentryConfig.from_mapping({"enabled": True, "interval_sec": 60, "hold_sec": 120, "points": [
        {"name": "Gate", "dwell_sec": 45}, {"name": "Driveway", "dwell_sec": 60}, {"name": "Porch", "dwell_sec": 30, "night_preset": "Porch"}]}))
    backend.sentry = lambda: manager

    if args.setup:  # the first-run wizard, with two made-up cameras on the "network"
        import tempfile
        from osprey import camera_finder
        from osprey.setup_wizard import SetupManager
        service.setup = SetupManager(tempfile.mkdtemp(prefix="osprey-demo-") + "/osprey.json", token="demo")
        camera_finder.scan = lambda: [  # type: ignore[assignment]
            {"ip": "192.0.2.21", "mac": "AABBCCDDEE01", "model": "UVC G5 PTZ", "hostname": "Front gate", "firmware": "5.5.13", "firmware_status": "tested", "managed": False, "ptz": True},
            {"ip": "192.0.2.22", "mac": "AABBCCDDEE02", "model": "UVC G5 PTZ", "hostname": "Back yard", "firmware": "5.5.13", "firmware_status": "tested", "managed": True, "ptz": True}]
    server = onvif.OnvifServer(service, port=args.port)
    stub = None
    if not args.no_assist:
        Assist.state = {"enabled": True, "decisions": decisions(), "survey_mode": "suggest",
                        "caps": {"quality": {"mode": "suggest"}, "survey": {"mode": "suggest"}, "patrol": {"mode": "observe"}}}
        stub = ThreadingHTTPServer(("127.0.0.1", 0), Assist)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        server.web.assist = assist_scope.AssistLink("t" * 20, frozenset(assist_scope.SCOPES), f"http://127.0.0.1:{stub.server_port}")
    server.start()
    for preset in camera.presets.values():  # thumbnails
        view = VIEWS[preset.name]
        state["image"] = scene(view[0], view[1], view[2], night=args.night)
        server.web._capture_thumbnail(service, preset.index)
    state["image"] = scene(0.5, night=args.night)
    for line in ("Camera adopted: Front gate (UVC G5 PTZ)", "Patrol moved to Gate", "Frigate address http://frigate.example:5000 is reachable",
                 "PTZ channel connected", "Assist applied exposure -1 at Porch"):
        logging.getLogger("osprey").info(line)
    logging.getLogger("osprey.ptz").warning("A motor reply took 1.4 s")
    print(f"Osprey demo console on http://127.0.0.1:{server.port}/ (Ctrl-C to stop)", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        manager.stop()
        server.stop()


if __name__ == "__main__":
    main()
