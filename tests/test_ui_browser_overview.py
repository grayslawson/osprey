"""The Overview home page and an accessibility sweep of every tab (axe-core), in both themes and at phone width.
Opt-in like the other browser checks; the axe test also needs ``axe-playwright-python`` and skips without it."""

from __future__ import annotations

from typing import Any

import pytest

import browsers
from test_ui_browser_assist import served  # noqa: F401  (a server with a stub Assist and one waiting suggestion)

sync_api = browsers.sync_api
pytestmark = browsers.require()

VIEWS = ["overview", "live", "health", "logs", "settings", "patrol", "assist", "insights", "survey"]


def test_overview_is_home_and_says_what_needs_you(served: Any) -> None:  # noqa: F811
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{served.port}/")
        tab.get_by_role("heading", name="Needs you").wait_for()
        assert tab.locator("#ov-status").is_visible()
        tab.locator(".needs").get_by_text("1 Assist suggestion is waiting").wait_for()  # the count loads after boot
        assert tab.get_by_label("Sections").get_by_role("link", name="Overview").get_attribute("aria-current") == "page"
        browser.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 390])
def test_no_accessibility_violations_on_any_tab(served: Any, scheme: str, width: int) -> None:  # noqa: F811
    axe_mod = pytest.importorskip("axe_playwright_python.sync_playwright")
    axe = axe_mod.Axe()
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme).new_page()
        found: list[str] = []
        for view in VIEWS:
            tab.goto(f"http://127.0.0.1:{served.port}/#/{view}")
            tab.reload()
            tab.locator("#main h1").wait_for(state="attached")
            tab.wait_for_timeout(500)
            found += [f"{view}: {v['id']} {v['nodes'][0]['html'][:80]}" for v in axe.run(tab).response["violations"]]
        browser.close()
    assert not found, "\n".join(found)
