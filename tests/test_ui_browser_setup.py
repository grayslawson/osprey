"""The first-run wizard in a real browser: the first steps work with a fake network scan, the progress text follows the
steps, and axe finds no accessibility violations on any step in both themes. Opt-in like the other browser checks."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import browsers
from osprey import camera_finder, onvif
from osprey.setup_wizard import SetupManager
from tests_support import a_camera

sync_api = browsers.sync_api
pytestmark = browsers.require()

CAMERAS = [
    {"ip": "192.0.2.21", "mac": "AABBCCDDEE01", "model": "UVC G5 PTZ", "hostname": "Front gate", "firmware": "5.5.13",
     "firmware_status": "tested", "managed": False, "ptz": True},
    {"ip": "192.0.2.22", "mac": "AABBCCDDEE02", "model": "UVC G5 PTZ", "hostname": "Back yard", "firmware": "5.5.13",
     "firmware_status": "tested", "managed": True, "ptz": True},
]


@pytest.fixture
def wizard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[onvif.OnvifServer]:
    monkeypatch.setattr(camera_finder, "scan", lambda: CAMERAS)
    manager = SetupManager(tmp_path / "osprey.json", token="t")
    backend = onvif.Backend(camera=lambda: a_camera(), stream_uri=lambda t: f"rtsp://127.0.0.1/{t}",
                            snapshot_uri=lambda t: f"http://127.0.0.1/snapshot/{t}")
    server = onvif.OnvifServer(onvif.Services(backend, "127.0.0.1", port=0, setup=manager), port=0, bind_host="127.0.0.1")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _to_camera_step(tab: Any, server: onvif.OnvifServer) -> None:
    tab.goto(f"http://127.0.0.1:{server.port}/setup?token=t")
    tab.locator("[data-step=welcome] [data-next]:not([disabled])").click()
    tab.fill("input[name=host]", "192.0.2.10")
    tab.fill("input[name=admin_password]", "correct horse battery")
    tab.click("#network-form button[type=submit]")


def test_wizard_walks_to_a_chosen_camera_and_shows_progress(wizard: onvif.OnvifServer) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        _to_camera_step(tab, wizard)
        tab.get_by_text("Found 2 cameras").wait_for()
        assert "Step 3 of 8: Camera" in tab.inner_text("#step-text")
        tab.locator("#cameras li").nth(1).locator("input").check()
        tab.get_by_text("managed by a controller").first.wait_for()
        assert tab.input_value("input[name=mac]") == "AABBCCDDEE02"
        assert tab.is_visible("#managed-help")
        browser.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_wizard_steps_have_no_accessibility_violations(wizard: onvif.OnvifServer, scheme: str) -> None:
    axe_mod = pytest.importorskip("axe_playwright_python.sync_playwright")
    axe = axe_mod.Axe()
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_context(color_scheme=scheme, viewport={"width": 390, "height": 900}).new_page()
        found: list[str] = []
        _to_camera_step(tab, wizard)
        tab.get_by_text("Found 2 cameras").wait_for()
        tab.locator("#cameras li").nth(1).locator("input").check()
        for step in ("welcome", "network", "camera", "adopt", "frigate", "check", "done"):
            tab.evaluate("(s) => document.querySelectorAll('section[data-step]').forEach((x) => { x.hidden = x.dataset.step !== s; })", step)
            found += [f"{step}: {v['id']} {v['nodes'][0]['html'][:80]}" for v in axe.run(tab).response["violations"]]
        browser.close()
    assert not found, "\n".join(found)
