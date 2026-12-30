"""The Logs tab in a real browser: repeated lines group into one row that expands, search still finds lines inside a
group, live records extend the top group in place, and axe finds nothing in either theme. Opt-in like the other browser
checks; the axe test also needs ``axe-playwright-python``."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any

import pytest

import browsers
from osprey import onvif
from osprey.logbuffer import LogBuffer
from test_webapi import make

sync_api = browsers.sync_api
pytestmark = browsers.require()

CLOCK = "osprey.media video2: timeline rebased (camera clock stepped {} ms in {} ms)"
QUEUE = "queue depth {} after {} items"


@pytest.fixture
def served() -> Iterator[Any]:
    logs = LogBuffer()
    service, _recorder = make(logs=logs)
    server = onvif.OnvifServer(service, port=0)
    logger = logging.getLogger("test.ui.logs")
    old_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(logs)
    server.start()
    try:
        logger.info(CLOCK.format(-1341, 4))
        logger.info(CLOCK.format(-1290, 5))
        logger.info(CLOCK.format(-1100, 6))  # three in a row: one group, at the bottom
        logger.warning("camera 2 went quiet")
        logger.info("startup finished")
        logger.info(CLOCK.format(-900, 7))  # same text again, but not consecutive: its own row
        logger.info(QUEUE.format(12, 30))  # two in a row at the top: the live group
        logger.info(QUEUE.format(11, 28))
        yield server
    finally:
        logger.removeHandler(logs)
        logger.setLevel(old_level)
        server.stop()


ROWS = 5  # [queue x2] [clock] [startup] [warning] [clock x3]


def open_logs(p: Any, port: int, scheme: str = "light", width: int = 1280) -> tuple[Any, Any]:
    browser = browsers.launch(p)
    tab = browser.new_context(viewport={"width": width, "height": 900}, color_scheme=scheme).new_page()
    tab.goto(f"http://127.0.0.1:{port}/#/logs")
    tab.locator(".log-list > li").nth(ROWS - 1).wait_for()  # the CSP forbids string predicates, so wait on a locator
    return browser, tab


def test_grouping_is_consecutive_and_ignores_digits(served: Any) -> None:
    entries = [
        {"seq": 6, "timestamp": "t", "level": "INFO", "logger": "a", "message": "x 9 ms"},
        {"seq": 5, "timestamp": "t", "level": "INFO", "logger": "a", "message": "x 1 ms"},
        {"seq": 4, "timestamp": "t", "level": "INFO", "logger": "b", "message": "x 2 ms"},
        {"seq": 3, "timestamp": "t", "level": "INFO", "logger": "a", "message": "y"},
        {"seq": 2, "timestamp": "t", "level": "INFO", "logger": "a", "message": "x 3 ms"},
        {"seq": 1, "timestamp": "t", "level": "WARNING", "logger": "a", "message": "x 4 ms"},
    ]
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{served.port}/")
        groups = tab.evaluate(
            """async (entries) => {
                const { groupRepeats } = await import('/ui/components/logs.js');
                return groupRepeats(entries).map((g) => g.entries.map((e) => e.seq));
            }""", entries)
        browser.close()
    assert groups == [[6, 5], [4], [3], [2], [1]]


def test_repeats_group_and_expand_from_the_keyboard(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser, tab = open_logs(p, served.port)
        toggle = tab.get_by_role("button", name="Show 3 lines")
        assert toggle.get_attribute("aria-expanded") == "false"
        group = tab.locator("li.log-group", has=toggle)
        assert group.locator(".log-count").inner_text() == "×3"
        assert tab.locator(".log-members").count() == 0
        toggle.focus()
        tab.keyboard.press("Enter")
        tab.get_by_role("button", name="Hide 3 lines").wait_for()
        tab.locator(".log-members li").nth(2).wait_for()
        assert tab.locator(".log-members li").count() == 3
        assert tab.get_by_role("button", name="Hide 3 lines").get_attribute("aria-expanded") == "true"
        assert tab.get_by_role("button", name="Hide 3 lines").get_attribute("aria-controls") == "log-group-" + \
            tab.locator(".log-members").get_attribute("id").removeprefix("log-group-")
        tab.keyboard.press("Space")
        tab.get_by_role("button", name="Show 3 lines").wait_for()
        assert tab.locator(".log-members").count() == 0
        browser.close()


def test_search_matches_lines_inside_a_group(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser, tab = open_logs(p, served.port)
        tab.get_by_label("Search").fill("in 5 ms")  # only one of the three repeats
        tab.get_by_text("1 record(s) shown.").wait_for()
        assert tab.locator(".log-toggle").count() == 0
        tab.get_by_label("Search").fill("clock stepped")  # the four matches are now consecutive, so one group
        tab.get_by_role("button", name="Show 4 lines").wait_for()
        browser.close()


def test_live_record_extends_the_top_group_in_place(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser, tab = open_logs(p, served.port)
        top = tab.get_by_role("button", name="Show 2 lines", exact=True)
        top.wait_for()
        tab.evaluate("window.__toggle = document.querySelector('.log-toggle')")
        # The live path: the SSE handler calls pushLogs on the same module instance the page uses.
        tab.evaluate("""async () => {
            const { pushLogs } = await import('/ui/store.js');
            pushLogs([{ seq: 10000, timestamp: '2026-12-01T00:00:00Z', epoch: 0, level: 'INFO',
                        logger: 'test.ui.logs', message: 'queue depth 10 after 27 items' }]);
        }""")
        tab.get_by_role("button", name="Show 3 lines", exact=True).nth(0).wait_for()
        assert tab.evaluate("document.querySelector('.log-toggle') === window.__toggle")
        assert tab.locator(".log-list > li").count() == ROWS  # no new row: the group grew
        browser.close()


def test_filters_persist_and_pause_live_tail_buffers(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser, tab = open_logs(p, served.port)
        tab.get_by_label("Minimum level").select_option("WARNING")
        tab.get_by_label("Search").fill("quiet")
        tab.get_by_text("1 record(s) shown.").wait_for()
        tab.reload()
        tab.get_by_text("1 record(s) shown.").wait_for()
        assert tab.get_by_label("Minimum level").input_value() == "WARNING"
        assert tab.get_by_label("Search").input_value() == "quiet"

        # Reset filters to inspect live tail pause/resume
        tab.get_by_label("Minimum level").select_option("INFO")
        tab.get_by_label("Search").fill("")
        tab.locator(".log-list > li").nth(ROWS - 1).wait_for()
        tab.get_by_role("button", name="Pause live tail").click()
        tab.evaluate("""async () => {
            const { pushLogs } = await import('/ui/store.js');
            pushLogs([
                { seq: 20001, timestamp: '2026-12-01T00:00:01Z', epoch: 0, level: 'INFO',
                  logger: 'test.ui.logs', message: 'buffered line one' },
                { seq: 20002, timestamp: '2026-12-01T00:00:02Z', epoch: 0, level: 'INFO',
                  logger: 'test.ui.logs', message: 'buffered line two' },
            ]);
        }""")
        tab.get_by_role("button", name="Resume live tail (2 new)").wait_for()
        assert tab.locator(".log-list").get_by_text("buffered line one").count() == 0
        tab.get_by_role("button", name="Resume live tail (2 new)").click()
        tab.get_by_text("buffered line two").wait_for()
        browser.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 390])
def test_logs_with_a_group_open_pass_axe(served: Any, scheme: str, width: int) -> None:
    axe_mod = pytest.importorskip("axe_playwright_python.sync_playwright")
    axe = axe_mod.Axe()
    with sync_api.sync_playwright() as p:
        browser, tab = open_logs(p, served.port, scheme, width)
        tab.get_by_role("button", name="Show 3 lines", exact=True).click()
        tab.get_by_role("button", name="Hide 3 lines", exact=True).wait_for()
        found = [f"{v['id']} {v['nodes'][0]['html'][:80]}" for v in axe.run(tab).response["violations"]]
        browser.close()
    assert not found, "\n".join(found)
