"""The Survey tab pan/zoom controls and 44px accessible pin hit targets in a real browser."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

import browsers
from osprey import assist_scope, onvif
from test_webapi import make

sync_api = browsers.sync_api
pytestmark = browsers.require()

SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="800" height="400"><rect width="800" height="400" fill="#234"/></svg>'
STATUS = {
    "enabled": True,
    "busy": False,
    "mode": "suggest",
    "first_run": False,
    "pending": 1,
    "can_revert": False,
    "run": None,
    "schedule": None,
    "maps": {"day": {"id": 1, "ts": time.time()}},
}
MAP = {
    "id": 1,
    "size": [800, 400],
    "extent": [-100, -40, 100, 40],
    "coverage": 0.9,
    "used_model": True,
    "seams": {"mean": 0.92},
    "geometry": {"pan_deg": 200, "tilt_deg": 80},
    "regions": [{"id": "r1", "label": "door", "center": [0, 0], "area": 1000, "interest": 0.9}],
    "changes": [],
    "proposals": [
        {"id": 11, "type": "preset", "action": "create", "name": "Front door", "status": "pending",
         "az": 0, "el": 0, "reason": "Main entrance.", "interest": 0.9, "zoom": 0.2},
    ],
}


class _SurveyAssist(BaseHTTPRequestHandler):
    def log_message(self, *_a: Any) -> None:
        pass

    def _send(self, body: bytes, content_type: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/survey/status"):
            self._send(json.dumps(STATUS).encode())
        elif self.path.startswith("/survey/map"):
            self._send(json.dumps(MAP).encode())
        elif self.path.startswith("/survey/panorama.jpg") or self.path.startswith("/survey/overlay.png"):
            self._send(SVG, "image/svg+xml")
        else:
            self._send(json.dumps({"ok": True}).encode())


@pytest.fixture
def served() -> Iterator[Any]:
    service, _recorder = make()
    server = onvif.OnvifServer(service, port=0)
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _SurveyAssist)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    server.web.assist = assist_scope.AssistLink("t" * 20, frozenset(assist_scope.SCOPES), f"http://127.0.0.1:{stub.server_port}")
    server.start()
    try:
        yield server
    finally:
        server.stop()
        stub.shutdown()
        stub.server_close()


def test_survey_zoom_pan_and_pin_touch_target(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 1280, "height": 900})
        tab.goto(f"http://127.0.0.1:{served.port}/#/survey")
        stage = tab.locator(".survey-stage")
        stage.wait_for()
        pin = tab.locator(".survey-pin").first
        pin.wait_for()

        # Visual pin stays 32px, invisible ::after hit target is 44x44px
        dims = tab.evaluate("""() => {
            const el = document.querySelector('.survey-pin');
            const rect = el.getBoundingClientRect();
            const after = getComputedStyle(el, '::after');
            return { w: rect.width, h: rect.height, aw: after.width, ah: after.height };
        }""")
        assert round(dims["w"]) == 32 and round(dims["h"]) == 32, dims
        assert dims["aw"] == "44px" and dims["ah"] == "44px", dims

        # Zoom controls: + zooms to 150%, drag pans, Reset restores 100%
        assert tab.locator(".survey-zoom-readout").inner_text() == "100%"
        tab.get_by_role("button", name="Zoom in panorama").click()
        assert tab.locator(".survey-zoom-readout").inner_text() == "150%"
        assert stage.get_attribute("data-zoomed") == "true"

        box = stage.bounding_box()
        assert box is not None
        tab.mouse.move(box["x"] + box["width"] * 0.25, box["y"] + box["height"] * 0.25)
        tab.mouse.down()
        tab.mouse.move(box["x"] + box["width"] * 0.35, box["y"] + box["height"] * 0.35, steps=4)
        tab.mouse.up()
        transform = tab.locator(".survey-canvas").evaluate("el => el.style.transform")
        assert "scale(1.5)" in transform and "translate(" in transform, transform

        tab.get_by_role("button", name="Reset panorama zoom").click()
        assert tab.locator(".survey-zoom-readout").inner_text() == "100%"
        assert stage.get_attribute("data-zoomed") == "false"

        # Ctrl+wheel zooms in without breaking pin click
        tab.mouse.move(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5)
        tab.keyboard.down("Control")
        tab.mouse.wheel(0, -100)
        tab.keyboard.up("Control")
        assert tab.locator(".survey-zoom-readout").inner_text() != "100%"

        pin.click()
        tab.get_by_role("complementary", name="Proposal Front door").wait_for()
        browser.close()
