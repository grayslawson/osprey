"""The in-page confirm panel: Cancel (the default) writes nothing, Confirm performs the action. Opt-in like the other
browser checks; the axe check also needs ``axe-playwright-python``."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

import browsers
from osprey import assist_scope, onvif
from osprey.model import Position, Preset
from tests_support import a_camera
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


@pytest.fixture
def optional_tabs() -> Iterator[Any]:
    """Two cameras and Assist switched on, so the bar has all ten tabs (Cameras, Assist, Insights, Survey too)."""
    first, _ = make()
    second_camera = a_camera()
    second_camera.mac = "02:00:00:00:00:02"
    second, _ = make(second_camera)
    second.auth = first.auth
    registry = onvif.CameraRegistry(first)
    registry.register(second)
    server = onvif.OnvifServer(first, port=0, registry=registry)
    server.web.assist = assist_scope.AssistLink("t" * 20, frozenset(assist_scope.SCOPES), "http://127.0.0.1:9")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def test_phone_tab_bar_scrolls_with_an_end_fade_and_keeps_the_active_tab_in_view(optional_tabs: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 390, "height": 900})
        tab.goto(f"http://127.0.0.1:{optional_tabs.port}/#/live")
        wait_until(tab, "() => document.querySelectorAll('.tabs a').length === 10")
        row = tab.locator(".tabs-row")
        assert row.evaluate("e => e.scrollWidth > e.clientWidth")  # the bar scrolls sideways
        wait_until(tab, "() => getComputedStyle(document.querySelector('.tabs'), '::after').opacity === '1'")
        assert "fade-end" in tab.get_by_label("Sections").get_attribute("class")
        assert "fade-start" not in tab.get_by_label("Sections").get_attribute("class")  # nothing scrolled past the start
        tab.close()

        tab = browser.new_page(viewport={"width": 390, "height": 900})
        tab.goto(f"http://127.0.0.1:{optional_tabs.port}/#/survey")  # the last tab starts out of view
        tab.locator('.tabs a[aria-current="page"]').wait_for()
        assert_in_bar(tab)
        wait_until(tab, "() => getComputedStyle(document.querySelector('.tabs'), '::before').opacity === '1'")
        # A route change (not a click) brings the new active tab into view too.
        tab.evaluate("document.querySelector('.tabs-row').scrollLeft = 0")
        tab.evaluate("location.hash = '#/insights'")
        tab.locator('.tabs a[aria-current="page"]', has_text="Insights").wait_for()
        assert_in_bar(tab)
        browser.close()


def wait_until(tab: Any, predicate: str, timeout: float = 5.0) -> None:
    """Poll a page predicate. ``wait_for_function`` would eval a string, which the console's CSP refuses."""
    deadline = time.monotonic() + timeout
    while not tab.evaluate(predicate):
        assert time.monotonic() < deadline, predicate
        time.sleep(0.05)


def assert_in_bar(tab: Any) -> None:
    bar = tab.locator(".tabs-row").bounding_box()
    link = tab.locator('.tabs a[aria-current="page"]').bounding_box()
    assert bar["x"] <= link["x"] and link["x"] + link["width"] <= bar["x"] + bar["width"], (bar, link)


def test_no_fade_when_every_tab_fits(served: Any) -> None:
    server, _ = served
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 390, "height": 900})
        tab.goto(f"http://127.0.0.1:{server.port}/#/live")
        tab.locator(".tabs a").first.wait_for()
        assert tab.locator(".tabs a").count() == 6
        assert tab.get_by_label("Sections").get_attribute("class") == "tabs"
        tab.close()
        wide = browser.new_page(viewport={"width": 1280, "height": 900})
        wide.goto(f"http://127.0.0.1:{server.port}/#/live")
        wide.locator(".tabs a").first.wait_for()
        assert wide.get_by_label("Sections").get_attribute("class") == "tabs"
        browser.close()


# The zone of the focused element, in the order Tab should visit them on a phone.
FOCUS_ZONE = """() => {
  const focused = document.activeElement;
  for (const [selector, zone] of [[".stage", "picture"], [".pad", "pad"], [".zoom", "zoom"],
                                   [".live-presets", "presets"], [".live-controls", "controls"]]) {
    if (focused.closest(selector)) return zone;
  }
  return focused.tagName.toLowerCase();
}"""


def test_phone_live_tab_order_follows_the_screen(optional_tabs: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page(viewport={"width": 390, "height": 900})
        tab.goto(f"http://127.0.0.1:{optional_tabs.port}/#/live")
        tab.locator(".stage").focus()
        zones = ["picture"]  # the stage has the focus to begin with
        for _ in range(40):
            tab.keyboard.press("Tab")
            zone = tab.evaluate(FOCUS_ZONE)
            if not zones or zones[-1] != zone:
                zones.append(zone)
            if zone == "presets":
                break
        browser.close()
    assert zones == ["picture", "pad", "zoom", "controls", "presets"], zones


def test_settings_reboot_camera_confirms_before_posting() -> None:
    service, _ = make()
    reboot_calls: list[int] = []

    def do_reboot() -> tuple[bool, str, int]:
        reboot_calls.append(1)
        return True, "ok", 0

    service.backend.reboot_camera = do_reboot
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        with sync_api.sync_playwright() as p:
            browser = browsers.launch(p)
            tab = browser.new_page(viewport={"width": 1280, "height": 900})
            tab.goto(f"http://127.0.0.1:{server.port}/#/settings")
            tab.locator("section[aria-labelledby='camera-title'] dl.kv").wait_for()
            reboot_btn = tab.get_by_role("button", name="Reboot camera")
            reboot_btn.wait_for()
            assert not reboot_btn.is_disabled()

            reboot_btn.click()
            dialog = tab.get_by_role("alertdialog", name="Reboot camera?")
            dialog.wait_for()
            assert tab.evaluate("document.activeElement.textContent") == "Cancel"
            tab.get_by_role("button", name="Cancel").click()
            dialog.wait_for(state="detached")
            assert reboot_calls == []

            reboot_btn.click()
            dialog.wait_for()
            dialog.get_by_role("button", name="Reboot camera").click()
            dialog.wait_for(state="detached")
            wait_until(tab, "() => document.body.textContent.includes('Reboot requested.')")
            assert reboot_calls == [1]

            service.backend.camera_connected = lambda: False
            tab.reload()
            tab.locator("section[aria-labelledby='camera-title'] dl.kv").wait_for()
            assert tab.get_by_role("button", name="Reboot camera").is_disabled()
            browser.close()
    finally:
        server.stop()

