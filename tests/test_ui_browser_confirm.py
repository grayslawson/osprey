"""The in-page confirm panel: Cancel (the default) writes nothing, Confirm performs the action. Opt-in like the other
browser checks; the axe check also needs ``axe-playwright-python``."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

import browsers
from osprey import onvif
from osprey.model import Position, Preset
from test_webapi import make

sync_api = browsers.sync_api
pytestmark = browsers.require()


@pytest.fixture
def served() -> Iterator[Any]:
    service, recorder = make()
    assert recorder.camera is not None
    recorder.camera.presets[7] = Preset(7, "Gate", Position())
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        yield server, recorder
    finally:
        server.stop()


def open_panel(p: Any, port: int, scheme: str = "light", width: int = 1280) -> tuple[Any, Any]:
    browser = browsers.launch(p)
    tab = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme).new_page()
    native: list[str] = []

    def native_dialog(d: Any) -> None:  # a native window.confirm would land here
        native.append(d.message)
        d.dismiss()

    tab.on("dialog", native_dialog)
    tab.goto(f"http://127.0.0.1:{port}/#/live")
    tab.get_by_role("button", name="Delete", exact=True).click()
    tab.get_by_role("alertdialog", name="Delete preset?").wait_for()
    assert not native
    return browser, tab


def test_cancel_is_default_and_writes_nothing(served: Any) -> None:
    server, recorder = served
    with sync_api.sync_playwright() as p:
        browser, tab = open_panel(p, server.port)
        panel = tab.get_by_role("alertdialog")
        assert panel.get_attribute("aria-modal") == "true"
        assert 'Delete the preset "Gate"? This cannot be undone.' in panel.inner_text()
        assert tab.evaluate("document.activeElement.textContent") == "Cancel"
        tab.keyboard.press("Tab"); tab.keyboard.press("Tab")  # the focus stays inside the panel
        assert tab.evaluate("!!document.activeElement.closest('dialog.confirm')")
        tab.keyboard.press("Escape")
        panel.wait_for(state="detached")
        assert tab.evaluate("document.activeElement.textContent") == "Delete"  # focus returns to the opener
        tab.get_by_role("button", name="Delete", exact=True).click()
        tab.get_by_role("button", name="Cancel").click()
        tab.get_by_role("alertdialog").wait_for(state="detached")
        browser.close()
    assert recorder.presets_gone == []


def test_confirm_performs_the_action(served: Any) -> None:
    server, recorder = served
    with sync_api.sync_playwright() as p:
        browser, tab = open_panel(p, server.port)
        tab.get_by_role("button", name="Delete preset").click()
        tab.get_by_role("alertdialog").wait_for(state="detached")
        tab.wait_for_function("true")
        browser.close()
    assert recorder.presets_gone == [7]


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_panel_has_no_accessibility_violations(served: Any, scheme: str) -> None:
    axe_mod = pytest.importorskip("axe_playwright_python.sync_playwright")
    server, _ = served
    with sync_api.sync_playwright() as p:
        browser, tab = open_panel(p, server.port, scheme, 390)
        found = axe_mod.Axe().run(tab).response["violations"]
        browser.close()
    assert not found, [v["id"] for v in found]



def y_of(tab: Any) -> Any:
    return lambda sel: tab.locator(sel).first.bounding_box()["y"]


def test_phone_live_puts_the_pad_and_zoom_before_the_presets(served: Any) -> None:
    server, _ = served
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        for width, phone in ((390, True), (1280, False)):
            tab = browser.new_page(viewport={"width": width, "height": 900})
            tab.goto(f"http://127.0.0.1:{server.port}/#/live")
            tab.locator(".pad").wait_for()
            top = y_of(tab)
            stage = tab.locator(".stage").bounding_box()
            assert (top(".pad") < top(".live-presets")) == phone
            if phone:
                assert stage["y"] < top(".pad") < top(".zoom") < top(".live-presets")
                assert top(".pad") < 600  # steerable without scrolling on a phone
            tab.close()
        browser.close()


def test_phone_tab_bar_shows_every_tab_inside_the_screen(served: Any) -> None:
    server, _ = served
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 390, "height": 900})
        tab.goto(f"http://127.0.0.1:{server.port}/#/live")
        tab.locator(".tabs a").first.wait_for()
        boxes = [link.bounding_box() for link in tab.locator(".tabs a").all()]
        assert len(boxes) == 6  # Overview, Live, Health, Logs, Settings, Patrol
        assert all(box and box["x"] >= 0 and box["x"] + box["width"] <= 390 for box in boxes), boxes
        browser.close()
