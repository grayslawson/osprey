"""Browser checks of the operator console with Playwright. Opt-in: skipped unless Playwright and a
Chrome/Chromium are installed (``OSPREY_BROWSER`` names the executable). Run with
``pip install playwright && python3 -m pytest osprey/tests/test_ui_browser.py``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")
CHROME = os.environ.get("OSPREY_BROWSER") or shutil.which("google-chrome") or shutil.which("chromium")
pytestmark = pytest.mark.skipif(CHROME is None, reason="no Chrome or Chromium found")

import test_webapi_backup as backup_tests  # noqa: E402
from test_webapi_backup import _bundle, _p  # noqa: E402

served = backup_tests.served  # the fixture that serves a fake camera


@pytest.fixture
def page(served: Any) -> Any:
    with sync_api.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{served[0].port}/#/settings")
        yield tab
        browser.close()


def test_restore_from_the_settings_tab(page: Any, served: Any, tmp_path: Path) -> None:
    camera = served[1]
    file = tmp_path / "b.json"
    file.write_text(json.dumps(_bundle(_p(2, "drive", focus=300))))
    page.get_by_role("heading", name="Backup and restore").wait_for()
    page.set_input_files("input[type=file]", str(file))
    page.get_by_text("1 preset").wait_for()
    assert 2 not in camera.presets  # choosing a file only checks it
    page.get_by_role("button", name="Restore", exact=True).click()
    page.get_by_text("Restored.").wait_for()
    assert camera.presets[2].position.focus == 300
