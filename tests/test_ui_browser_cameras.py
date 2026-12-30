"""The camera grid and the lease pill in a real browser: two cameras, one tile each; a hand-control hold shows."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

import browsers
from test_webapi import two_cameras

sync_api = browsers.sync_api
pytestmark = browsers.require()


@pytest.fixture
def served() -> Iterator[Any]:
    server, first, second, second_id = two_cameras()
    try:
        yield server, first, second_id
    finally:
        server.stop()


def test_grid_shows_every_camera_and_opens_one(served: Any) -> None:
    server, _first, second_id = served
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{server.port}/")
        tab.get_by_label("Sections").get_by_role("link", name="Cameras").click()
        tab.locator(".camera-tile").nth(1).wait_for()
        assert tab.locator(".camera-tile").count() == 2
        tab.locator(f'[data-camera="{second_id}"] a').click()
        tab.wait_for_url(f"**/#/live?cam={second_id}")
        browser.close()


def test_lease_pill_says_the_camera_is_free(served: Any) -> None:
    server, _first, _second = served
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{server.port}/")
        tab.locator(".app-header").get_by_text("Camera free").wait_for()
        browser.close()


def test_cameras_cadence_persists_and_badges_render(served: Any) -> None:
    server, _first, _second = served
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{server.port}/#/cameras")
        tab.locator(".camera-tile").nth(1).wait_for()
        select = tab.get_by_label("Refresh")
        assert select.input_value() == "5000"
        select.select_option("2000")
        tab.reload()
        tab.locator(".camera-tile").nth(1).wait_for()
        assert tab.get_by_label("Refresh").input_value() == "2000"
        select.select_option("0")
        tab.reload()
        tab.locator(".camera-tile").nth(1).wait_for()
        assert tab.get_by_label("Refresh").input_value() == "0"
        first_tile = tab.locator(".camera-tile").first
        first_tile.get_by_text("Online").wait_for()
        first_tile.get_by_text("Camera free").wait_for()
        first_tile.get_by_role("link", name="Live now").wait_for()
        tab.locator(".camera-tile").nth(1).get_by_role("link", name="Open live").wait_for()
        browser.close()
