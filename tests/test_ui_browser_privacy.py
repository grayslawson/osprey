"""Draw a privacy zone in a real browser, then check the picture the server hands out is black there.
Opt-in like the other browser checks: needs Playwright, Chrome and ffmpeg."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
CHROME = os.environ.get("OSPREY_BROWSER") or shutil.which("google-chrome") or shutil.which("chromium")
FFMPEG = shutil.which("ffmpeg")
pytestmark = pytest.mark.skipif(CHROME is None or FFMPEG is None, reason="needs Chrome and ffmpeg")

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
        [FFMPEG or "", "-loglevel", "error", "-f", "lavfi", "-i", "color=white:size=200x100", "-frames:v", "1",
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
        browser = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        tab = browser.new_page(viewport={"width": 1300, "height": 1100})
        tab.goto(f"http://127.0.0.1:{served.port}/")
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
    raw = subprocess.run([FFMPEG or "", "-loglevel", "error", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"],
                         input=jpeg, capture_output=True, check=True).stdout
    assert raw[50 * 200 + 60] < 30  # inside the zone (x 10-50%, y 10-90%)
    assert raw[50 * 200 + 170] > 220  # outside it
