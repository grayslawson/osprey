"""Finds a browser (and ffmpeg) for the Playwright checks.

Locally the checks skip when Playwright, a browser or ffmpeg is missing. CI sets
``OSPREY_REQUIRE_BROWSER=1``, so a missing piece fails the run instead of skipping it quietly.
Order: ``OSPREY_BROWSER``, then Playwright's own Chromium (``playwright install chromium``), then a system
Chrome or Chromium.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest

REQUIRED = os.environ.get("OSPREY_REQUIRE_BROWSER") == "1"
FFMPEG = shutil.which("ffmpeg")


try:
    from playwright import sync_api as sync_api
except ImportError:  # Playwright is a CI/dev extra
    sync_api = None  # type: ignore[assignment]


def _find() -> str | None:
    if os.environ.get("OSPREY_BROWSER"):
        return os.environ["OSPREY_BROWSER"]
    if sync_api is not None:
        with sync_api.sync_playwright() as p:
            bundled = p.chromium.executable_path
        if Path(bundled).exists():
            return bundled
    return shutil.which("google-chrome") or shutil.which("chromium")


CHROME = _find()


def require(*, ffmpeg: bool = False) -> Any:
    """The module-level ``pytestmark``: skip locally, fail in CI, when a needed tool is missing."""
    missing = [name for name, ok in (("Playwright", sync_api is not None), ("a browser", CHROME is not None),
                                      ("ffmpeg", FFMPEG is not None or not ffmpeg)) if not ok]
    if missing and REQUIRED:
        raise RuntimeError(f"OSPREY_REQUIRE_BROWSER=1 but missing: {', '.join(missing)}")
    return pytest.mark.skipif(bool(missing), reason=f"needs {', '.join(missing)}")



def launch(p: Any) -> Any:
    return p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"])
