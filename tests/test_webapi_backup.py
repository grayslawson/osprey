"""Backup and restore over loopback HTTP: presets with focus, the patrol, and Assist's state.

A restore that fails half way must leave the camera as it was, and say so.
"""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from osprey import assist_scope
from osprey import onvif
from osprey.model import Position, Preset
from osprey.sentry_manager import SentryManager
from osprey.sentry_runtime import MovementGate, SentryConfig
from test_webapi import make
from test_webapi_sentry import World, client_for


def _bundle(*presets: dict[str, Any], sentry: Any = None, assist: Any = None) -> dict[str, Any]:
    return {"format": "osprey-backup", "version": 1,
            "cameras": {"default": {"presets": list(presets), "sentry": sentry}}, "assist": assist}


def _p(index: int, name: str, focus: int = 231) -> dict[str, Any]:
    return {"index": index, "name": name, "pan": 100 + index, "tilt": 9000, "zoom": 5, "focus": focus}


class Fake:
    """The camera's preset table and what refuses."""

    def __init__(self) -> None:
        self.refuse_slot: int | None = None
        self.removed: list[int] = []


@pytest.fixture
def served(tmp_path: Path) -> Any:
    service, recorder = make()
    world, fake = World(), Fake()
    camera = recorder.camera
    assert camera is not None
    camera.presets[1] = Preset(1, "gate", Position(10, 20, 3, 231))
    manager = SentryManager(goto_preset=world.goto, tracking_active=world.tracking_active,
                            camera_idle=world.camera_idle, gate=MovementGate(), preset_names=world.presets)
    manager.configure(camera.mac, SentryConfig.from_mapping(
        {"enabled": False, "points": [{"name": "gate"}]}))

    def restore(presets: list[Preset]) -> str | None:
        if fake.refuse_slot in {p.index for p in presets}:
            return f"the camera refused slot {fake.refuse_slot}"
        camera.presets.update({p.index: p for p in presets})
        return None

    def remove(index: int) -> bool:
        fake.removed.append(index)
        return camera.presets.pop(index, None) is not None

    service.backend.sentry = lambda: manager
    service.backend.restore_presets = restore
    service.backend.remove_preset = remove
    server = onvif.OnvifServer(service, port=0)
    server.web.backup_dir = tmp_path / "backups"
    server.start()
    try:
        yield server, camera, manager, fake, tmp_path
    finally:
        manager.stop()
        server.stop()


def test_export_carries_presets_with_focus_and_the_patrol(served: Any) -> None:
    server, *_ = served
    status, body = client_for(server).json("GET", "/api/v1/backup")
    assert status == HTTPStatus.OK
    assert body["format"] == "osprey-backup"
    assert body["cameras"]["default"]["presets"] == [
        {"index": 1, "name": "gate", "pan": 10, "tilt": 20, "zoom": 3, "focus": 231}]
    assert body["cameras"]["default"]["sentry"]["points"] == [{"name": "gate"}]
    assert body["assist"] is None


def test_restore_writes_presets_focus_and_patrol_and_keeps_a_snapshot(served: Any) -> None:
    server, camera, manager, _fake, tmp = served
    client = client_for(server)
    sentry = {"enabled": False, "interval_sec": 45, "points": [{"name": "drive"}]}
    status, body = client.json("POST", "/api/v1/backup/restore", {
        "bundle": _bundle(_p(2, "drive", focus=300), sentry=sentry)})
    assert status == HTTPStatus.OK, body
    assert camera.presets[2].position.focus == 300
    assert 1 in camera.presets  # a restore never deletes a slot it does not mention
    config = manager.config(camera.mac)
    assert config is not None and config.interval_sec == 45
    snapshots = list((tmp / "backups").glob("pre-restore-*.json"))
    assert len(snapshots) == 1 and oct(snapshots[0].stat().st_mode & 0o777) == "0o600"
    assert json.loads(snapshots[0].read_text())["cameras"]["default"]["presets"][0]["name"] == "gate"


def test_a_dry_run_changes_nothing(served: Any) -> None:
    server, camera, *_ = served
    status, body = client_for(server).json("POST", "/api/v1/backup/restore", {
        "bundle": _bundle(_p(2, "drive")), "dry_run": True})
    assert status == HTTPStatus.OK and body["cameras"]["default"] == {"presets": 1, "sentry": False}
    assert set(camera.presets) == {1}


def test_a_failed_restore_puts_everything_back(served: Any) -> None:
    server, camera, manager, fake, _tmp = served
    fake.refuse_slot = 3
    # Slot 2 is fine; the camera then refuses slot 3. Nothing may change.
    status, body = client_for(server).json("POST", "/api/v1/backup/restore", {
        "bundle": _bundle(_p(2, "drive"), _p(3, "side"), sentry={"enabled": False, "points": [{"name": "drive"}]})})
    assert status == HTTPStatus.CONFLICT
    assert body["error"]["code"] == "restore_failed" and "refused slot 3" in body["error"]["message"]
    assert set(camera.presets) == {1}


def test_a_late_failure_rolls_back_the_cameras_already_restored(served: Any) -> None:
    server, camera, manager, _fake, _tmp = served
    # The patrol goes on after the presets; make its first write fail, so the presets must come back.
    real, calls = manager.configure, []

    def broken(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("boom")
        real(*args, **kwargs)
    manager.configure = broken
    status, body = client_for(server).json("POST", "/api/v1/backup/restore", {
        "bundle": _bundle(_p(2, "drive"), sentry={"enabled": False, "points": [{"name": "drive"}]})})
    assert status == HTTPStatus.CONFLICT and "Everything was put back" in body["error"]["hint"]
    assert set(camera.presets) == {1}


@pytest.mark.parametrize("bundle", [
    {"format": "other"},
    {"format": "osprey-backup", "version": 2, "cameras": {}},
    _bundle({"index": 2, "name": "x", "pan": "1", "tilt": 1, "zoom": 1, "focus": 1}),
    _bundle(_p(2, "a"), _p(3, "A")),
    _bundle(_p(99, "scratch")),
    _bundle(_p(2, "a"), sentry={"interval_sec": 0}),
])
def test_a_bad_bundle_is_refused_before_anything_changes(served: Any, bundle: Any) -> None:
    server, camera, *_ = served
    status, body = client_for(server).json("POST", "/api/v1/backup/restore", {"bundle": bundle})
    assert status == HTTPStatus.BAD_REQUEST and body["error"]["code"] == "bad_backup"
    assert set(camera.presets) == {1}


def test_unknown_cameras_are_skipped_and_reported(served: Any) -> None:
    server, *_ = served
    bundle = _bundle(_p(2, "drive"))
    bundle["cameras"]["elsewhere"] = {"presets": [], "sentry": None}
    status, body = client_for(server).json("POST", "/api/v1/backup/restore", {"bundle": bundle, "dry_run": True})
    assert status == HTTPStatus.OK and body["skipped"] == ["elsewhere"]


def test_restore_needs_the_csrf_header(served: Any) -> None:
    server, *_ = served
    status, _ = client_for(server).json("POST", "/api/v1/backup/restore", {"bundle": _bundle()}, csrf=False)
    assert status == HTTPStatus.FORBIDDEN


class _Assist(BaseHTTPRequestHandler):
    seen: list[tuple[str, dict[str, Any]]] = []
    refuse = False

    def log_message(self, *_a: Any) -> None:
        pass

    def _reply(self, status: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        self._reply(200, {"tables": {"kv": {"columns": ["key", "value"], "rows": [["enabled", "true"]]}}})

    def do_POST(self) -> None:  # noqa: N802
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, data))
        if self.refuse and not data.get("dry_run"):
            self._reply(409, {"error": {"code": "refused", "message": "Assist said no"}})
        else:
            self._reply(200, {"ok": True})


@pytest.fixture
def with_assist(served: Any) -> Any:
    server, *rest = served
    _Assist.seen, _Assist.refuse = [], False
    stub = ThreadingHTTPServer(("127.0.0.1", 0), _Assist)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    server.web.assist = assist_scope.AssistLink("t" * 20, frozenset(assist_scope.SCOPES),
                                                f"http://127.0.0.1:{stub.server_port}")
    try:
        yield server, *rest
    finally:
        stub.shutdown()
        stub.server_close()


def test_assist_state_travels_in_the_bundle(with_assist: Any) -> None:
    server, *_ = with_assist
    client = client_for(server)
    _, body = client.json("GET", "/api/v1/backup")
    assert body["assist"]["tables"]["kv"]["rows"] == [["enabled", "true"]]
    status, _ = client.json("POST", "/api/v1/backup/restore", {"bundle": body})
    assert status == HTTPStatus.OK
    assert [p for p, d in _Assist.seen] == ["/restore", "/restore"]  # a check, then the write
    assert _Assist.seen[0][1]["dry_run"] is True


def test_assist_refusing_the_write_rolls_the_presets_back(with_assist: Any) -> None:
    server, camera, *_ = with_assist
    _Assist.refuse = True
    status, body = client_for(server).json("POST", "/api/v1/backup/restore", {
        "bundle": _bundle(_p(2, "drive"), assist={"tables": {}})})
    assert status == HTTPStatus.CONFLICT and body["error"]["message"] == "Assist said no"
    assert set(camera.presets) == {1}


def test_the_controller_undoes_written_slots_when_the_camera_refuses_one() -> None:
    from test_adoption_flow import _ptz_harness
    ctl, session, _wire = _ptz_harness()
    mac = session.camera.mac
    session.camera.presets[1] = Preset(1, "gate", Position(10, 20, 3, 231))
    sent: list[tuple[int, int]] = []

    def acked(_session: Any, _name: str, payload: dict[str, Any], timeout: float | None = None) -> bool | None:
        item = payload["items"][0]
        sent.append((item["index"], item["focus"]))
        return bool(item["index"] != 3)

    ctl._request_acked = acked  # type: ignore[assignment]
    why = ctl.restore_presets(mac, [Preset(1, "gate", Position(1, 2, 3, 300)), Preset(3, "side", Position(1, 2, 3, 4))])
    assert why is not None and "slot 3" in why
    assert sent == [(1, 300), (3, 4), (1, 231)]  # slot 1 went back to its old focus
    assert session.camera.presets[1].position.focus == 231 and 3 not in session.camera.presets
