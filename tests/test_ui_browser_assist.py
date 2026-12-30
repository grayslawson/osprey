"""The Assist tab in a real browser, against a stub Assist service: the tab loads, a waiting suggestion can be applied, and
the on/off switch and the capability controls reach Assist. Opt-in like the other browser checks (Playwright and Chrome)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

import browsers
from osprey import assist_scope, onvif
from test_webapi import make

sync_api = browsers.sync_api
pytestmark = browsers.require()

PENDING = {"id": 7, "ts": time.time(), "problem": "glare", "preset": "Gate", "scene": "Night", "confidence": 0.8, "source": "rules",
           "summary": "Glare on the gate view.", "change": "exposure -1", "expect": "Less glare.", "status": "pending"}
STATUS = {"enabled": True, "paused": False, "implemented": ["quality"], "capabilities": {"quality": {"mode": "suggest"}},
          "budgets": {"moves": {"used": 1, "limit": 6}, "model_calls": {"used": 3, "limit": 240}},
          "models": {"calls_today": 3, "left": 237}}


class _Assist(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict[str, Any]]] = []

    def log_message(self, *_a: Any) -> None:
        pass

    def _reply(self, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/decisions"):
            self._reply({"decisions": [PENDING]})
        else:
            self._reply(STATUS)

    def do_POST(self) -> None:  # noqa: N802
        n = int(self.headers.get("Content-Length") or 0)
        self.seen.append((self.path, json.loads(self.rfile.read(n) or b"{}")))
        self._reply({"ok": True})

    def do_DELETE(self) -> None:  # noqa: N802
        self.seen.append((f"DELETE {self.path}", {}))
        self._reply({"ok": True})


@pytest.fixture
def served() -> Iterator[Any]:
    service, _recorder = make()
    server = onvif.OnvifServer(service, port=0)
    _Assist.seen = []
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _Assist)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    server.web.assist = assist_scope.AssistLink("t" * 20, frozenset(assist_scope.SCOPES), f"http://127.0.0.1:{stub.server_port}")
    server.start()
    try:
        yield server
    finally:
        server.stop()
        stub.shutdown()
        stub.server_close()


def test_assist_tab_shows_waiting_work_and_sends_the_buttons(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{served.port}/")
        tab.get_by_label("Sections").get_by_role("link", name="Assist").click()
        tab.get_by_text("Waiting for you (1)").wait_for()
        assert tab.get_by_role("heading", name="Glare at Gate, night").is_visible()
        assert tab.get_by_text("Model calls today: 3, 237 left.").is_visible()
        tab.get_by_role("button", name="Apply").click()
        tab.locator(".assist-note").get_by_text("Applied.").wait_for()
        tab.get_by_role("switch").first.click()
        tab.locator(".assist-note").get_by_text("Assist is off.").wait_for()
        browser.close()
    assert ("/decisions/7/approve", {}) in _Assist.seen
    assert ("/settings", {"enabled": False}) in _Assist.seen


def test_assist_confirmations_use_modal_confirm_host(served: Any) -> None:
    with sync_api.sync_playwright() as p:
        browser = browsers.launch(p)
        tab = browser.new_page()
        tab.goto(f"http://127.0.0.1:{served.port}/#/assist")
        tab.get_by_text("Waiting for you (1)").wait_for()

        # Auto mode triggers modal ConfirmHost; Cancel sends nothing.
        tab.get_by_role("radiogroup", name="Picture quality").get_by_role("radio", name="Auto").click()
        dialog = tab.get_by_role("alertdialog", name="Turn on Auto for Picture quality?")
        dialog.wait_for()
        assert tab.locator("dialog.confirm").is_visible()
        dialog.get_by_role("button", name="Cancel").click()
        dialog.wait_for(state="detached")
        assert ("/settings", {"capabilities": {"quality": {"mode": "auto"}}}) not in _Assist.seen

        # Confirming Auto sends the setting.
        tab.get_by_role("radiogroup", name="Picture quality").get_by_role("radio", name="Auto").click()
        dialog.wait_for()
        dialog.get_by_role("button", name="Turn on Auto").click()
        dialog.wait_for(state="detached")
        tab.locator(".assist-note").get_by_text("quality set to auto.").wait_for()
        assert ("/settings", {"capabilities": {"quality": {"mode": "auto"}}}) in _Assist.seen

        # Forget everything triggers modal ConfirmHost; Cancel sends nothing, Confirm deletes.
        tab.get_by_role("button", name="Forget everything").click()
        forget_dialog = tab.get_by_role("alertdialog", name="Forget everything?")
        forget_dialog.wait_for()
        assert tab.locator("dialog.confirm").is_visible()
        forget_dialog.get_by_role("button", name="Cancel").click()
        forget_dialog.wait_for(state="detached")
        assert ("DELETE /data", {}) not in _Assist.seen

        tab.get_by_role("button", name="Forget everything").click()
        forget_dialog.wait_for()
        forget_dialog.get_by_role("button", name="Forget everything").click()
        forget_dialog.wait_for(state="detached")
        tab.locator(".assist-note").get_by_text("Assist forgot everything.").wait_for()
        assert ("DELETE /data", {}) in _Assist.seen
        browser.close()
