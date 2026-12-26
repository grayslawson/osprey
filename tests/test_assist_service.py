"""Assist's models, HTTP API, console path and notifications, around the simulated camera."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from osprey.assist import config as acfg
from osprey.assist import cli
from osprey.assist.decide import Decider
from osprey.assist.engine import Engine
from osprey.assist.notify import Callbacks, Notifier, parse_notify
from osprey.assist.providers import build_provider
from osprey.assist.server import AssistServer
from osprey.assist.store import Store
from assist_world import TOKEN, Clock, World
from stub_models import StubModels, decisions_body
from test_assist_loop import goto
from test_assist_notify import FakeAdapter
from test_webapi import Client


LINK_TOKEN = "kestrel-link-token-for-tests"


class Stack:
    def __init__(self, tmp: Path, stub: StubModels | None = None, *, task: dict[str, Any] | None = None,
                 mode: str = "suggest", provider: dict[str, Any] | None = None) -> None:
        self.clock = Clock()
        self.world = World(tmp, self.clock)
        raw: dict[str, Any] = {"enabled": True, "storage": {"dir": str(tmp / "state")}, "osprey": {"token_file": str(self.world.token_file)},
                               "listen": {"port": 1}, "capabilities": {"quality": {"mode": mode, "settle_sec": 1, "isp_settle_sec": 1}}}
        if stub is not None:
            raw["providers"] = {"gw": {"kind": "decisions", "base_url": stub.url, "path": "/decisions", "allow_frames": True,
                                       **(provider or {})}}
            raw["tasks"] = {"quality.diagnose": {"mode": "model", "provider": "gw", "model": "stub-d", "send_frames": True, **(task or {})}}
        self.cfg = acfg.parse(raw)
        self.store = Store(self.cfg.state_dir, clock=self.clock)
        providers = {n: build_provider(n, p) for n, p in self.cfg.providers.items()}
        self.engine = Engine(self.cfg, self.store, {"default": self.world.client}, Decider(self.cfg.tasks, providers, self.store.log_call),
                             clock=self.clock, sleep=self.clock.sleep)
        self.link_token_file = tmp / "link-token"
        self.link_token_file.write_text(LINK_TOKEN + "\n", encoding="utf-8")
        self.server = AssistServer(("127.0.0.1", 0), self.engine, str(self.world.token_file), str(self.link_token_file))
        self.server.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def call(self, method: str, path: str, body: object = None, token: str | None = TOKEN) -> tuple[int, Any]:
        req = urllib.request.Request(self.url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as reply:
                raw = reply.read()
                return reply.status, (json.loads(raw) if reply.headers.get_content_type() == "application/json" else raw)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def warm_and_detect(self) -> int:
        goto(self, "BackPorch")
        self.world.glare, glare = None, self.world.glare
        for _ in range(10):
            self.engine.check("default", "manual")
            self.clock.now += 700
        self.world.glare = glare
        return next(i for i in [self.engine.check("default", "arrival") for _ in range(2)] if i)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.world.close()
        self.store.close()


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    s = Stack(tmp_path)
    try:
        yield s
    finally:
        s.close()


GLARE_ANSWER = {
    "problem": {"type": "choice", "choice": "glare", "probabilities": {"glare": 0.92, "ok": 0.08}},
    "lever": {"type": "choice", "choice": "night_view", "probabilities": {"night_view": 0.9, "none": 0.1}},
    "fix_needed": {"type": "noul", "noul": 0.95},
}


def test_a_decision_model_can_lead_the_diagnosis(tmp_path: Path) -> None:
    with StubModels(decisions_reply=decisions_body(GLARE_ANSWER)) as stub:
        s = Stack(tmp_path, stub)
        try:
            decision = s.warm_and_detect()
            row = s.store.decision(decision)
            assert row is not None and row["source"].startswith("model:") and row["status"] == "pending"
            request = next(r for r in stub.requests if r["path"] == "/decisions")
            assert any(isinstance(x, dict) and x.get("type") == "image_url" for x in request["json"]["state"])
            assert s.store.calls_today() >= 1
        finally:
            s.close()


def test_model_budget_counters_come_from_one_source(tmp_path: Path) -> None:
    with StubModels(decisions_reply=decisions_body(GLARE_ANSWER)) as stub:
        s = Stack(tmp_path, stub)
        try:
            s.warm_and_detect()
            st = s.engine.status()
            m, b = st["models"], st["budgets"]["model_calls"]
            used = sum(p.budget.calls_today for p in s.engine.decider.providers.values())
            assert used >= 1 and m["calls_today"] == b["used"] == used
            assert b["limit"] == sum(p.budget.max_per_day for p in s.engine.decider.providers.values())
            assert m["left"] <= b["limit"] - b["used"]   # the hourly cap may lower it, never raise it
        finally:
            s.close()


def test_frames_stay_home_unless_both_sides_allow_them(tmp_path: Path) -> None:
    with StubModels(decisions_reply=decisions_body(GLARE_ANSWER)) as stub:
        s = Stack(tmp_path, stub, task={"send_frames": False})
        try:
            s.warm_and_detect()
            sent = [r for r in stub.requests if r["path"] == "/decisions"]
            assert sent and not any(isinstance(x, dict) for r in sent for x in r["json"]["state"])
        finally:
            s.close()


def test_a_dead_model_falls_back_to_the_rules(tmp_path: Path) -> None:
    with StubModels(decisions_reply="http_500") as stub:
        s = Stack(tmp_path, stub, task={"mode": "both"})
        try:
            decision = s.warm_and_detect()
            row = s.store.decision(decision)
            assert row is not None and row["source"] == "rules"
            failed_row = s.store._fetchone("SELECT COUNT(*) AS c FROM model_calls WHERE ok=0")
            assert failed_row is not None and failed_row["c"] >= 1
        finally:
            s.close()


def test_the_http_api_needs_the_token_and_drives_the_loop(stack: Stack) -> None:
    assert stack.call("GET", "/status", token=None)[0] == 401
    assert stack.call("GET", "/status", token="nope")[0] == 401
    decision = stack.warm_and_detect()
    status, body = stack.call("GET", "/status")
    assert status == 200 and body["pending"] == 1 and body["capabilities"]["quality"]["mode"] == "suggest"
    assert body["implemented"] == ["quality", "survey", "presets", "patrol", "followup"] and "budgets" in body
    status, body = stack.call("GET", "/decisions?status=pending&limit=5")
    assert status == 200 and [d["id"] for d in body["decisions"]] == [decision]
    first = body["decisions"][0]
    assert first["change"].startswith("New night view") and len(first["glare_map"]) == 96
    status, raw = stack.call("GET", f"/frames/{first['after_frame']}.jpg")
    assert status == 200 and raw.startswith(b"\xff\xd8")
    assert stack.call("GET", "/frames/..%2f..%2fetc%2fpasswd.jpg")[0] == 404
    assert stack.call("POST", f"/decisions/{decision}/reject", {"reason": "because"})[0] == 409
    status, body = stack.call("POST", f"/decisions/{decision}/approve", {})
    assert status == 200 and body["status"] == "applied"
    assert "BackPorchNight" in stack.world.preset_names()
    assert stack.call("POST", f"/decisions/{decision}/approve", {})[0] == 409  # no double apply
    status, body = stack.call("POST", f"/decisions/{decision}/undo", {})
    assert status == 200 and body["status"] == "undone"


def test_the_link_token_reads_two_routes_and_nothing_else(stack: Stack) -> None:
    for path in ("/arrival", "/survey/frigate.json"):
        status, _ = stack.call("GET", path, token=LINK_TOKEN)
        assert status not in (401, 403), path
    # Kestrel must never steer the camera or change Assist: every other route, and every other method, is refused.
    for method, path in (("GET", "/status"), ("GET", "/settings"), ("GET", "/decisions?status=pending"), ("GET", "/insights"),
                         ("GET", "/survey/status"), ("GET", "/survey/maps"), ("GET", "/frames/1.jpg"), ("GET", "/exemplars"),
                         ("POST", "/survey/frigate.json"), ("POST", "/survey/start"), ("POST", "/decisions/1/approve"),
                         ("POST", "/settings"), ("POST", "/arrival"), ("DELETE", "/arrival")):
        status, body = stack.call(method, path, {} if method != "GET" else None, token=LINK_TOKEN)
        assert status == 403 and body["error"]["code"] == "forbidden_scope", (method, path, status)
    assert stack.call("GET", "/arrival", token="wrong")[0] == 401
    assert stack.call("GET", "/arrival", token=None)[0] == 401
    assert stack.call("GET", "/status")[0] == 200  # the console token still reaches everything
    status, _ = stack.call("GET", "/arrival")
    assert status == 200


def test_without_a_link_token_file_the_link_route_stays_closed(tmp_path: Path) -> None:
    s = Stack(tmp_path)
    try:
        s.server.link_token_file = None
        assert s.call("GET", "/arrival", token=LINK_TOKEN)[0] == 401
        assert s.call("GET", "/arrival", token="")[0] == 401  # an empty bearer never matches an empty token
    finally:
        s.close()


def test_settings_change_modes_and_the_kill_switch(stack: Stack) -> None:
    status, body = stack.call("POST", "/settings", {"capabilities": {"quality": {"mode": "observe"}}})
    assert status == 200 and body["capabilities"]["quality"]["mode"] == "observe"
    for cap in ("patrol", "followup", "presets", "survey"):
        status, body = stack.call("POST", "/settings", {"capabilities": {cap: {"mode": "act"}}})
        assert status == 200 and body["capabilities"][cap]["mode"] == "act", cap
    assert stack.call("POST", "/settings", {"capabilities": {"bogus": {"mode": "act"}}})[0] == 409
    assert stack.call("POST", "/settings", {"capabilities": {"quality": {"mode": "reckless"}}})[0] == 409
    assert stack.call("POST", "/settings", {"surprise": 1})[0] == 409
    status, body = stack.call("POST", "/settings", {"enabled": False})
    assert status == 200 and body["enabled"] is False
    assert stack.call("POST", "/check", {})[0] == 409  # off means off


def test_forget_everything(stack: Stack) -> None:
    stack.warm_and_detect()
    assert stack.call("DELETE", "/data")[0] == 200
    assert stack.store.decisions() == [] and list(stack.store.frames_dir.glob("*/*.jpg")) == []


def test_the_console_reaches_assist_through_osprey(stack: Stack) -> None:
    from osprey import assist_scope
    stack.world.server.web.assist = assist_scope.AssistLink(TOKEN, frozenset({"quality"}), stack.url)
    console = Client(stack.world.server)
    console.session()
    decision = stack.warm_and_detect()
    status, body = console.json("GET", "/api/v1/assist/decisions?status=pending")
    assert status == 200 and body["decisions"][0]["id"] == decision
    status, data = console.json("POST", f"/api/v1/assist/decisions/{decision}/reject", {"reason": "not_a_problem"})
    assert status == 200 and data["status"] == "rejected"
    status, _, raw = console.request("GET", f"/api/v1/assist/frames/{body['decisions'][0]['before_frame']}.jpg")
    assert status == 200 and raw.startswith(b"\xff\xd8")
    status, state = console.json("GET", "/api/v1/cameras/default/state")
    assert state["assist"] == {"enabled": True}


def test_home_assistant_can_approve_over_mqtt(stack: Stack) -> None:
    adapter = FakeAdapter()
    def decide(i: int, verdict: str, reason: str, principal: str) -> None:
        if verdict == "approve":
            stack.engine.approve(i, principal)
        else:
            stack.engine.reject(i, principal, reason)

    notifier = Notifier(parse_notify({"base_topic": "osprey", "device": "default"}), adapter, Callbacks(
        decide,
        stack.engine.set_enabled, stack.engine.set_mode, lambda: None,
        lambda: next(iter(stack.engine.view(r) for r in stack.store.decisions(statuses=("pending",), limit=1)), None)), stack.store.frame)
    stack.engine.notifier = notifier
    notifier.start()
    decision = stack.warm_and_detect()
    assert any("assist" in t and "suggestion" in t.lower() for t in adapter.topics())
    topic = "osprey/default/assist/command/decision"
    adapter.subs[topic](topic, json.dumps({"id": decision, "verdict": "approve"}).encode(), False)
    assert stack.store.decision(decision)["status"] == "applied"  # type: ignore[index]


def test_eval_scores_rules_against_labelled_frames(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import assist_scenes as sc
    from assist_world import write_cases
    clean = sc.scene(night=True, seed=3)
    write_cases(tmp_path / "cases", {"a": ("ok", clean), "b": ("glare", sc.add_glare(clean, 0.9, 0.4, 0.3)),
                                     "c": ("over", sc.expose(clean, 3.0))})
    config = tmp_path / "osprey-assist.json"
    config.write_text(json.dumps({"enabled": True, "storage": {"dir": str(tmp_path / "s")}}), encoding="utf-8")
    out = tmp_path / "result.json"
    assert cli.main(["--config", str(config), "eval", "--cases", str(tmp_path / "cases"), "--out", str(out)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["cases"] == 3 and summary["mode"] == "rules" and summary["rules_accuracy"] >= 0.66
    assert len(json.loads(out.read_text())["detail"]) == 3


def test_eval_can_try_a_model_against_the_same_frames(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import assist_scenes as sc
    from assist_world import write_cases
    write_cases(tmp_path / "cases", {"b": ("glare", sc.add_glare(sc.scene(night=True, seed=3), 0.9, 0.4, 0.3))})
    with StubModels(decisions_reply=decisions_body(GLARE_ANSWER)) as stub:
        config = tmp_path / "osprey-assist.json"
        config.write_text(json.dumps({"enabled": True, "storage": {"dir": str(tmp_path / "s")},
                                      "providers": {"gw": {"kind": "decisions", "base_url": stub.url, "allow_frames": True}}}),
                          encoding="utf-8")
        assert cli.main(["--config", str(config), "eval", "--cases", str(tmp_path / "cases"), "--mode", "model",
                         "--provider", "gw", "--model", "stub-d", "--send-frames"]) == 0
        summary = json.loads(capsys.readouterr().out)
        assert summary["accuracy"] == 1.0 and summary["model_calls"] == 1 and summary["usable_rate"] == 1.0
        assert summary["cost"] == pytest.approx(0.0001)


def test_purge_wants_a_yes(tmp_path: Path) -> None:
    config = tmp_path / "osprey-assist.json"
    config.write_text(json.dumps({"storage": {"dir": str(tmp_path / "s")}}), encoding="utf-8")
    assert cli.main(["--config", str(config), "purge"]) == 2
    assert cli.main(["--config", str(config), "purge", "--yes"]) == 0


def test_insights_report_trends_shares_and_model_cost(stack: Stack) -> None:
    stack.warm_and_detect()
    stack.store.log_call({"provider": "gw", "model": "m1", "task": "quality.diagnose", "ms": 120, "cost": 0.004, "ok": True})
    stack.store.log_call({"provider": "gw", "model": "m1", "task": "quality.diagnose", "ms": 80, "cost": 0.002, "ok": False, "error": "x"})
    status, body = stack.call("GET", "/insights?days=1")
    assert status == 200 and body["camera"] == "default"
    preset = next(p for p in body["presets"] if p["preset"] == "BackPorch")
    assert preset["samples"] >= 10 and 0 < preset["share"] <= 1
    assert len(preset["sharp"]) == 40 and any(v is not None for v in preset["sharp"])
    assert abs(sum(p["share"] for p in body["presets"]) - 1) < 1e-9
    assert body["patrol"] == []
    now = stack.clock()
    stack.store.add_visit("default", "Gate", "day", now - 7200, now - 6600)
    stack.store.add_visit("default", "Gate", "day", now - 600, now - 300)
    stack.store.add_visit("default", "Yard", "day", now - 3000, now - 2900)
    gate, yard = stack.call("GET", "/insights?days=1")[1]["patrol"]
    assert (gate["point"], gate["visits"], gate["seconds"]) == ("Gate", 2, 900.0) and yard["point"] == "Yard"
    assert len(gate["series"]) == 40 and sum(gate["series"]) == 900.0 and gate["series"][-1] == 300.0
    assert body["model"]["calls"] == 2 and abs(body["model"]["cost"] - 0.006) < 1e-9
    assert body["model"]["by_day"][-1]["errors"] == 1
    assert body["model"]["by_task"][0]["task"] == "quality.diagnose"
    assert stack.call("GET", "/insights?days=soon")[0] == 409
    assert stack.call("GET", "/insights?camera=ghost")[0] == 409
    assert stack.call("GET", "/insights", token=None)[0] == 401


def test_insights_for_a_quiet_camera_are_empty_not_an_error(stack: Stack) -> None:
    status, body = stack.call("GET", "/insights")
    assert status == 200 and body["presets"] == [] and body["model"]["calls"] == 0 and body["decisions"] == {}


def test_the_console_may_proxy_insights_and_nothing_near_it() -> None:
    from osprey import assist_scope
    assert assist_scope.proxy_allowed("GET", "/insights")
    assert not assist_scope.proxy_allowed("POST", "/insights")
    assert not assist_scope.proxy_allowed("GET", "/insights/../data")


def test_exemplars_are_listed_and_pinned_over_the_api(stack: Stack) -> None:
    decision = stack.warm_and_detect()
    assert stack.call("POST", f"/decisions/{decision}/reject", {"reason": "not_a_problem"})[0] == 200
    status, body = stack.call("GET", "/exemplars")
    [ex] = body["exemplars"]
    assert status == 200 and ex["verdict"] == "reject" and not ex["pinned"]
    assert stack.call("POST", f"/exemplars/{ex['id']}/pin")[0] == 200
    assert stack.call("GET", "/exemplars")[1]["exemplars"][0]["pinned"]
    assert stack.call("POST", "/exemplars/999/pin")[0] == 409
    assert stack.call("GET", "/exemplars", token=None)[0] == 401

def test_two_cameras_keep_their_decisions_samples_and_status_apart(tmp_path: Path) -> None:
    clock = Clock()
    north = World(_dir(tmp_path, "n"), clock)
    south = World(_dir(tmp_path, "s"), clock, glare=None)  # the south camera has nothing to complain about
    raw = {"enabled": True, "storage": {"dir": str(tmp_path / "state")}, "osprey": {"token_file": str(north.token_file), "cameras": ["north", "south"]},
           "listen": {"port": 1}, "capabilities": {"quality": {"mode": "suggest", "settle_sec": 1, "isp_settle_sec": 1}}}
    cfg = acfg.parse(raw)
    store = Store(cfg.state_dir, clock=clock)
    engine = Engine(cfg, store, {"north": north.client, "south": south.client}, Decider(cfg.tasks, {}, store.log_call),
                    clock=clock, sleep=clock.sleep)
    try:
        for world, cam in ((north, "north"), (south, "south")):
            for _ in range(10):
                world.glare, glare = None, world.glare
                engine.check(cam, "manual")
                world.glare = glare
                clock.now += 700
        engine.check("north", "arrival")
        assert {s["camera"] for s in [dict(r) for r in store._fetchall("SELECT DISTINCT camera FROM samples")]} == {"north", "south"}
        status = engine.status()
        assert status["cameras"] == ["north", "south"] and set(status["per_camera"]) == {"north", "south"}
        counts = {r["camera"]: r["n"] for r in store._fetchall("SELECT camera, COUNT(*) AS n FROM samples GROUP BY camera")}
        assert counts["north"] >= 10 and counts["south"] >= 10
        assert all(d["camera"] == "north" for d in store.decisions())  # nothing was proposed for the quiet camera
        with pytest.raises(KeyError):
            engine.check("east", "manual")
    finally:
        store.close()
        north.close()
        south.close()


def _dir(base: Path, name: str) -> Path:
    path = base / name
    path.mkdir()
    return path


def test_status_reports_the_release_version(stack: Stack) -> None:
    from osprey.version import get_version

    version = get_version()
    assert version != "unknown" and stack.call("GET", "/status")[1]["version"] == version


def test_the_version_is_found_beside_the_source_tree_or_in_the_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.metadata as md

    import osprey.version as v

    root = tmp_path / "opt"
    (root / "src" / "osprey").mkdir(parents=True)
    (root / "VERSION").write_text("1.2.3\n")
    monkeypatch.setattr(v, "__file__", str(root / "src" / "osprey" / "version.py"))
    assert v.get_version() == "1.2.3"
    (root / "VERSION").unlink()
    monkeypatch.setattr(md, "version", lambda _n: (_ for _ in ()).throw(md.PackageNotFoundError()))
    monkeypatch.setenv("OSPREY_VERSION", "9.9.9")
    assert v.get_version() == "9.9.9"
