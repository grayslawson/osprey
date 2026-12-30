"""Draw a privacy zone in a real browser, then check the picture the server hands out is black there.
Opt-in like the other browser checks: needs Playwright, Chrome and ffmpeg."""

from __future__ import annotations

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import browsers

sync_api = browsers.sync_api

pytestmark = browsers.require(ffmpeg=True)

from osprey import onvif  # noqa: E402
from osprey import privacy  # noqa: E402
from osprey.model import Preset  # noqa: E402
from test_webapi import Client, make  # noqa: E402


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Any]:
    service, recorder = make()
    camera = recorder.camera
    assert camera is not None
    camera.presets[1] = Preset(1, "gate", camera.motion.position)
    recorder.image = subprocess.run(
        [browsers.FFMPEG or "", "-loglevel", "error", "-f", "lavfi", "-i", "color=white:size=200x100", "-frames:v", "1",
         "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1"], capture_output=True, check=True).stdout
    server = onvif.OnvifServer(service, port=0)
    server.web.privacy_store = privacy.PrivacyStore(tmp_path / "privacy.json")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_a_zone_drawn_in_the_console_is_black_in_what_the_server_sends(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 1300, "height": 1100})
        tab.goto(f"http://127.0.0.1:{served.port}/#/live")
        pad = tab.locator(".privacy-pad")
        pad.wait_for()
        tab.get_by_text("Drag on the picture").wait_for()
        box = pad.bounding_box()
        assert box is not None
        tab.mouse.move(box["x"] + box["width"] * 0.1, box["y"] + box["height"] * 0.1)
        tab.mouse.down()
        tab.mouse.move(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.9, steps=5)
        tab.mouse.up()
        tab.get_by_role("button", name="Save zones").click()
        tab.get_by_text("Privacy zones saved.").wait_for()
        browser.close()
    client = Client(served)
    _, _, jpeg = client.request("GET", "/api/v1/cameras/default/snapshot.jpg")
    raw = subprocess.run([browsers.FFMPEG or "", "-loglevel", "error", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
                         input=jpeg, capture_output=True, check=True).stdout
    assert raw[50 * 200 + 60] < 30  # inside the zone (x 10-50%, y 10-90%)
    assert raw[50 * 200 + 170] > 220  # outside it


def test_zone_move_resize_keyboard_nudge_numeric_and_delete(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 1300, "height": 1100})
        tab.goto(f"http://127.0.0.1:{served.port}/#/live")
        pad = tab.locator(".privacy-pad")
        pad.wait_for()
        tab.get_by_text("Drag on the picture").wait_for()
        box = pad.bounding_box()
        assert box is not None

        # Draw a zone at x: 10..40%, y: 10..50%
        tab.mouse.move(box["x"] + box["width"] * 0.1, box["y"] + box["height"] * 0.1)
        tab.mouse.down()
        tab.mouse.move(box["x"] + box["width"] * 0.4, box["y"] + box["height"] * 0.5, steps=5)
        tab.mouse.up()

        zone = pad.locator("[data-zone-index='0']")
        zone.wait_for()
        assert zone.get_attribute("aria-pressed") == "true"

        # Drag-to-move right by ~20%
        zbox = zone.bounding_box()
        assert zbox is not None
        tab.mouse.move(zbox["x"] + zbox["width"] / 2, zbox["y"] + zbox["height"] / 2)
        tab.mouse.down()
        tab.mouse.move(zbox["x"] + zbox["width"] / 2 + box["width"] * 0.2, zbox["y"] + zbox["height"] / 2, steps=5)
        tab.mouse.up()

        x_input = tab.locator(".zone-coords input").nth(0)
        moved_x = float(x_input.input_value())
        assert 25 <= moved_x <= 35, moved_x

        # Drag SE corner handle to widen by ~10%
        w_input = tab.locator(".zone-coords input").nth(2)
        before_w = float(w_input.input_value())
        handle = pad.locator("[data-handle='se']")
        hbox = handle.bounding_box()
        assert hbox is not None
        tab.mouse.move(hbox["x"] + hbox["width"] / 2, hbox["y"] + hbox["height"] / 2)
        tab.mouse.down()
        tab.mouse.move(hbox["x"] + hbox["width"] / 2 + box["width"] * 0.1, hbox["y"] + hbox["height"] / 2, steps=5)
        tab.mouse.up()
        after_w = float(w_input.input_value())
        assert after_w > before_w + 5, (before_w, after_w)

        # Numeric X/Y/W/H edit
        x_input.fill("20")
        x_input.dispatch_event("input")
        assert float(x_input.input_value()) == 20.0

        # Keyboard nudge (ArrowRight = +1%, Shift+ArrowRight = +5%)
        zone.focus()
        tab.keyboard.press("ArrowRight")
        assert abs(float(x_input.input_value()) - 21.0) < 0.2
        tab.keyboard.press("Shift+ArrowRight")
        assert abs(float(x_input.input_value()) - 26.0) < 0.2

        # Delete removes selected zone
        tab.keyboard.press("Delete")
        pad.locator("[data-zone-index='0']").wait_for(state="detached")
        tab.get_by_text("No zones.").wait_for()
        browser.close()
