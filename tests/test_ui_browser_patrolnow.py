"""The patrol countdown (patrolling and holding) and the preset thumbnails in the Patrol editor, against a real
SentryManager behind the console. Opt-in like the other browser checks; axe needs ``axe-playwright-python``."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

import browsers
from osprey import onvif
from osprey.model import Position, Preset
from osprey.sentry_manager import SentryManager
from osprey.sentry_runtime import MovementGate, SentryConfig
from test_webapi import make

sync_api = browsers.sync_api
pytestmark = browsers.require()


@pytest.fixture
def served() -> Iterator[Any]:
    service, recorder = make()
    assert recorder.camera is not None
    recorder.camera.presets[7] = Preset(7, "Gate", Position())
    recorder.camera.presets[8] = Preset(8, "Porch", Position())
    tracking: set[str] = set()
    manager = SentryManager(goto_preset=lambda c, n, s: True, tracking_active=lambda c, h: c in tracking,
                            camera_idle=lambda c: True, gate=MovementGate(),
                            preset_names=lambda c: ["Gate", "Porch", "Shed"])
    mac = recorder.camera.mac
    manager.configure(mac, SentryConfig.from_mapping({"enabled": True, "interval_sec": 300, "tracking_hold_sec": 120,
                                                      "points": [{"name": "Gate", "dwell_sec": 300}, {"name": "Porch"}, {"name": "Shed"}]}))
    service.backend.sentry = lambda: manager
    server = onvif.OnvifServer(service, port=0)
    server.start()
    server.web._capture_thumbnail(service, 7)  # Gate has a snapshot; Porch and Shed do not
    try:
        yield server, manager, tracking, mac
    finally:
        manager.stop()
        server.stop()


def patrol_page(p: Any, port: int, view: str, scheme: str = "light", width: int = 1280) -> tuple[Any, Any]:
    browser = browsers.launch(p)
    tab = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme).new_page()
    tab.goto(f"http://127.0.0.1:{port}/#/{view}")
    return browser, tab


def test_countdown_ticks_while_patrolling(served: Any) -> None:
    server, manager, _tracking, mac = served
    patrol = manager._runtimes[mac].patrol
    patrol.enable()
    patrol._next_move_at = 0.0
    patrol.step()  # visit Gate now; the next move is a full dwell away
    with sync_api.sync_playwright() as p:
        browser, tab = patrol_page(p, server.port, "live")
        box = tab.locator("#patrol-now")
        box.get_by_text("next").wait_for()
        assert "Gate" in box.inner_text() and "Porch" in box.inner_text() and "waits 300 s" in box.inner_text()
        first = int(box.locator("time").inner_text().split()[0])
        assert 290 <= first <= 300
        tab.wait_for_timeout(2300)
        assert int(box.locator("time").inner_text().split()[0]) <= first - 2
        browser.close()


@pytest.mark.parametrize(("cause", "words"), [("tracking", "person is being tracked"), ("manual", "manual control")])
def test_holding_says_why(served: Any, cause: str, words: str) -> None:
    server, manager, tracking, mac = served
    patrol = manager._runtimes[mac].patrol
    patrol.enable(now=0)
    if cause == "tracking":
        tracking.add(mac)
    else:
        manager._camera_idle = lambda c: False
    patrol.step(now=1e9)  # due long ago: the patrol finds the camera taken and stands down
    with sync_api.sync_playwright() as p:
        browser, tab = patrol_page(p, server.port, "live")
        box = tab.locator("#patrol-now")
        box.get_by_text(words).wait_for()
        assert box.locator("time").count() == 0  # no countdown while holding
        browser.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_patrol_editor_thumbnails_and_axe(served: Any, scheme: str) -> None:
    axe_mod = pytest.importorskip("axe_playwright_python.sync_playwright")
    server, *_ = served
    with sync_api.sync_playwright() as p:
        browser, tab = patrol_page(p, server.port, "patrol", scheme, 390)
        tab.locator(".point-thumb").first.wait_for()
        tab.wait_for_function("document.querySelector('.point-thumb img')?.complete")
        assert tab.locator(".point-thumb img").count() == 1  # Gate only
        assert tab.locator(".point-thumb img").get_attribute("loading") == "lazy"
        assert tab.request.get(tab.locator(".point-thumb img").get_attribute("src")).status == 200
        assert tab.locator(".point-thumb").count() == 3  # the others show a placeholder
        assert not axe_mod.Axe().run(tab).response["violations"]
        tab.goto(f"http://127.0.0.1:{server.port}/#/live")
        tab.locator("#patrol-now").wait_for()
        assert not axe_mod.Axe().run(tab).response["violations"]
        browser.close()
