"""HTTP wire-contract tests between Osprey and Kestrel.

Validates Osprey's actual AssistServer responses and PrivacyOffers outbound payloads
against Kestrel's expected schemas (mirrored from kestrel/{osprey,zonesets,privacy_offer}.py):
  - GET /survey/frigate.json
  - GET /arrival
  - POST /api/privacy-offers (offer & retract, MAX_ZONES=50, rv_osprey_ prefix)
  - link_token read-only route scoping and error handling
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from osprey import privacy
from osprey.assist import zoneset
from osprey.assist.privacy_offer import MAX_ZONES, PrivacyRefused, coordinates, mask_name, zone_id
from osprey.assist.server import LINK_ROUTES, AssistServer
from osprey.third_party.raptor_optics.frigate import DEFAULT_PREFIX
from osprey.third_party.raptor_optics.geometry import is_valid, parse_coords
from stub_models import StubModels, chat_body
from test_assist_loop import Rig
from test_survey import SRig

# Mirrors kestrel/src/kestrel/privacy_offer.py
_KESTREL_MAX_ZONES = 50
_KESTREL_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")


def _kestrel_mask_name(zid: str) -> str:
    return f"rv_osprey_{re.sub(r'[^a-z0-9_]+', '_', zid.lower())}"


def _kestrel_zone_name(preset: str, zone: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "_", preset).strip("_").lower() or "preset"
    return f"{slug}_{zone}"[: 64 - len(DEFAULT_PREFIX)]


def _validate_kestrel_privacy_offer(offer: dict[str, Any]) -> None:
    """Apply Kestrel's exact validation rules for POST /api/privacy-offers."""
    camera = offer.get("camera")
    assert isinstance(camera, str) and camera.strip(), f"invalid camera: {camera!r}"
    zones = offer.get("zones") or []
    retract = offer.get("retract") or []
    assert isinstance(zones, list) and isinstance(retract, list)
    assert len(zones) <= _KESTREL_MAX_ZONES, f"too many zones: {len(zones)}"
    assert len(retract) <= _KESTREL_MAX_ZONES, f"too many retractions: {len(retract)}"
    assert zones or retract, "offer must contain zones or retract"
    for rid in retract:
        assert isinstance(rid, str) and _KESTREL_ID_RE.match(rid), f"bad retract id: {rid!r}"
    for z in zones:
        assert isinstance(z, dict)
        zid = str(z.get("id", ""))
        assert _KESTREL_ID_RE.match(zid), f"bad zone id: {zid!r}"
        raw = z.get("coordinates") if z.get("coordinates") is not None else z.get("polygon")
        assert raw is not None, f"missing coordinates/polygon for {zid}"
        pts = parse_coords(raw) if isinstance(raw, str) else [(float(x), float(y)) for x, y in raw]
        assert is_valid(pts), f"invalid polygon for {zid}: {raw!r}"


def _drawing(_body: dict[str, Any]) -> dict[str, Any]:
    regions = [
        {"label": "sky", "polygon": [[0, 0], [1, 0], [1, 0.3], [0, 0.3]], "confidence": 0.9},
        {"label": "door", "polygon": [[0.4, 0.4], [0.6, 0.4], [0.6, 0.6], [0.4, 0.6]], "confidence": 0.8},
        {"label": "driveway", "polygon": [[0, 0.7], [1, 0.7], [1, 1], [0, 1]], "confidence": 0.9},
    ]
    return chat_body({"regions": regions})


class _CaptureKestrel:
    def __init__(self, status: int = 202) -> None:
        self.requests: list[tuple[str, str, dict[str, str], dict[str, Any]]] = []
        self.status = status
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append((self.command, self.path, hdrs, json.loads(raw)))
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def capture_kestrel() -> Iterator[_CaptureKestrel]:
    k = _CaptureKestrel()
    yield k
    k.close()


def _http_req(url: str, *, method: str = "GET", token: str | None = None, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310 - loopback test server
    try:
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - loopback test server
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def _start_assist_http(tmp_path: Path, engine: Any) -> tuple[AssistServer, str, str, str]:
    tok_file = tmp_path / "full_tok"
    link_file = tmp_path / "link_tok"
    tok_file.write_text("full-secret\n", encoding="utf-8")
    link_file.write_text("link-secret\n", encoding="utf-8")
    srv = AssistServer(("127.0.0.1", 0), engine, str(tok_file), str(link_file))
    srv.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}", "full-secret", "link-secret"


# ----------------------------------------------------------- GET /survey/frigate.json & GET /arrival

def test_survey_frigate_json_and_arrival_match_kestrel_contract(tmp_path: Path) -> None:
    task = {"mode": "model", "provider": "stub", "model": "m", "send_frames": True, "min_confidence": 0.3}
    with StubModels(chat_reply=_drawing) as models:
        rig = SRig(
            tmp_path,
            models=models,
            chat=True,
            tasks={"survey.label": task},
            survey={"frigate": {"url": "http://127.0.0.1:1", "camera": "ptz", "writer": "kestrel"}},
        )
        srv, base, full_tok, link_tok = _start_assist_http(tmp_path, rig.engine)
        try:
            # Before any survey: empty dict (still an object for Kestrel)
            status, empty = _http_req(f"{base}/survey/frigate.json?camera=default", token=link_tok)
            assert status == 200 and empty == {}

            run = rig.run()
            assert run["status"] == "ready"

            status, payload = _http_req(f"{base}/survey/frigate.json?camera=default", token=link_tok)
            assert status == 200
            assert isinstance(payload, dict)
            assert payload["writer"] == "kestrel"
            presets = payload["presets"]
            assert isinstance(presets, dict) and presets
            for preset_name, entry in presets.items():
                assert isinstance(preset_name, str) and preset_name
                assert isinstance(entry, dict)
                assert isinstance(entry["position"], dict)
                assert {"pan", "tilt", "zoom"} <= set(entry["position"])
                zones = entry["zones"]
                assert isinstance(zones, dict) and zones
                for label, z in zones.items():
                    coords = z["coordinates"]
                    assert isinstance(coords, str)
                    pts = parse_coords(coords)
                    assert is_valid(pts), f"invalid polygon for {preset_name}/{label}: {coords}"
                    # Zone ID parity between Osprey and Kestrel
                    assert zoneset.zone_id(preset_name, label) == DEFAULT_PREFIX + _kestrel_zone_name(preset_name, label)

            # Explicit kind=day works; invalid kind or unknown camera returns 409
            status, day_payload = _http_req(f"{base}/survey/frigate.json?camera=default&kind=day", token=link_tok)
            assert status == 200 and day_payload["presets"] == payload["presets"]
            status, _ = _http_req(f"{base}/survey/frigate.json?camera=default&kind=twilight", token=link_tok)
            assert status == 409
            status, _ = _http_req(f"{base}/survey/frigate.json?camera=missing", token=link_tok)
            assert status == 409

            # Legacy frigate proposal row without "suggestion" is skipped instead of 500
            smap = rig.svc.db.latest_map("default", "day")
            assert smap is not None
            rig.svc.db.add_proposal(smap["id"], "default", "frigate", {"note": "legacy file only"}, "written")
            status, after_legacy = _http_req(f"{base}/survey/frigate.json?camera=default&kind=day", token=link_tok)
            assert status == 200 and after_legacy["presets"] == payload["presets"]

            # Live cfg.survey.frigate.writer overrides stale stored proposal row's "writer" field
            import dataclasses
            rig.svc.db.add_proposal(
                smap["id"],
                "default",
                "frigate",
                {"suggestion": {"presets": payload["presets"]}, "writer": "off"},
                "pending",
            )
            status, live_no_kind = _http_req(f"{base}/survey/frigate.json?camera=default", token=link_tok)
            assert status == 200 and live_no_kind["writer"] == "kestrel"
            status, live_with_kind = _http_req(f"{base}/survey/frigate.json?camera=default&kind=day", token=link_tok)
            assert status == 200 and live_with_kind["writer"] == "kestrel"

            assert rig.engine.cfg.survey.frigate is not None
            rig.engine.cfg = dataclasses.replace(
                rig.engine.cfg,
                survey=dataclasses.replace(
                    rig.engine.cfg.survey,
                    frigate=dataclasses.replace(rig.engine.cfg.survey.frigate, writer="osprey"),
                ),
            )
            status, updated_no_kind = _http_req(f"{base}/survey/frigate.json?camera=default", token=link_tok)
            assert status == 200 and updated_no_kind["writer"] == "osprey"
            status, updated_with_kind = _http_req(f"{base}/survey/frigate.json?camera=default&kind=day", token=link_tok)
            assert status == 200 and updated_with_kind["writer"] == "osprey"

            # GET /arrival contract: {"cameras": {cam: {"arrival": {...seq}, "changed": {...seq}}}}
            rig.engine._emit("default", "arrival", {"preset": "Gate", "previous": None, "scene": "DAY"})
            rig.engine._emit("default", "changed", {"preset": "Gate", "reason": "operator"})
            status, arr = _http_req(f"{base}/arrival", token=link_tok)
            assert status == 200
            cam_ev = arr["cameras"]["default"]
            assert cam_ev["arrival"]["preset"] == "Gate"
            assert cam_ev["changed"]["preset"] == "Gate"
            assert isinstance(cam_ev["arrival"]["seq"], int)
            assert isinstance(cam_ev["changed"]["seq"], int)
            assert cam_ev["changed"]["seq"] > cam_ev["arrival"]["seq"]

            # Auth and read-only link_token scoping
            assert LINK_ROUTES == frozenset({"/arrival", "/survey/frigate.json"})
            assert _http_req(f"{base}/arrival", token=None)[0] == 401
            assert _http_req(f"{base}/arrival", token="wrong")[0] == 401
            for method, path in (
                ("GET", "/status"),
                ("GET", "/privacy"),
                ("GET", "/survey/maps"),
                ("GET", "/survey/proposals"),
                ("POST", "/arrival"),
                ("POST", "/survey/frigate.json"),
                ("POST", "/privacy/sync"),
                ("DELETE", "/data"),
            ):
                code, err = _http_req(f"{base}{path}", method=method, token=link_tok, body={} if method == "POST" else None)
                assert code == 403 and err["error"]["code"] == "forbidden_scope", (method, path, code, err)

            # Full token still accesses non-link routes
            assert _http_req(f"{base}/status", token=full_tok)[0] == 200
        finally:
            srv.shutdown()
            srv.server_close()
            rig.close()


# ----------------------------------------------------------- POST /api/privacy-offers

def test_privacy_offer_and_retract_match_kestrel_contract(tmp_path: Path, capture_kestrel: _CaptureKestrel) -> None:
    (tmp_path / "tok").write_text("kestrel-offer-tok\n", encoding="utf-8")
    rig = Rig(
        tmp_path,
        mode="off",
        world={"night": False, "glare": None},
        survey={
            "frigate": {
                "url": "http://127.0.0.1:1",
                "camera": "ptz",
                "offer_url": capture_kestrel.url,
                "offer_token_file": str(tmp_path / "tok"),
            },
            "schedule": None,
        },
    )
    try:
        rig.world.server.web._zones[rig.cam.mac] = [
            privacy.Zone("Neighbour Window!", 1, 0.1, 0.1, 0.2, 0.2),
            privacy.Zone("!!!", 2, 0.5, 0.2, 0.25, 0.3),
        ]
        rig.engine.privacy.sync("default")
        assert len(capture_kestrel.requests) == 2
        for method, path, hdrs, body in capture_kestrel.requests:
            assert method == "POST" and path == "/api/privacy-offers"
            assert hdrs["authorization"] == "Bearer kestrel-offer-tok"
            assert hdrs["content-type"] == "application/json"
            assert "retract" not in body
            assert body["camera"] == "ptz"
            assert isinstance(body["preset"], str) and body["preset"]
            _validate_kestrel_privacy_offer(body)
            for z in body["zones"]:
                assert set(z) == {"id", "name", "coordinates"}
                assert mask_name(z["id"]) == _kestrel_mask_name(z["id"])
                assert mask_name(z["id"]).startswith("rv_osprey_")

        # Retract when all zones are deleted
        capture_kestrel.requests.clear()
        rig.world.server.web._zones[rig.cam.mac] = []
        rig.engine.privacy.sync("default")
        assert len(capture_kestrel.requests) == 1
        method, path, hdrs, body = capture_kestrel.requests[0]
        assert method == "POST" and path == "/api/privacy-offers"
        assert hdrs["authorization"] == "Bearer kestrel-offer-tok"
        assert "zones" not in body and body["camera"] == "ptz"
        assert len(body["retract"]) == 2
        _validate_kestrel_privacy_offer(body)
    finally:
        rig.close()


def test_privacy_offer_caps_at_max_zones_50_for_offer_and_retract(tmp_path: Path, capture_kestrel: _CaptureKestrel) -> None:
    assert MAX_ZONES == _KESTREL_MAX_ZONES == 50
    (tmp_path / "tok").write_text("tok\n", encoding="utf-8")
    rig = Rig(
        tmp_path,
        mode="off",
        world={"night": False, "glare": None},
        survey={
            "frigate": {
                "url": "http://127.0.0.1:1",
                "camera": "ptz",
                "offer_url": capture_kestrel.url,
                "offer_token_file": str(tmp_path / "tok"),
            },
            "schedule": None,
        },
    )
    try:
        # 55 zones on one preset: first sync posts 50, second posts remaining 5
        rig.world.server.web._zones[rig.cam.mac] = [
            privacy.Zone(f"z{i}", 1, 0.01 * (i % 10), 0.01 * (i // 10), 0.05, 0.05) for i in range(55)
        ]
        rig.engine.privacy.sync("default")
        assert len(capture_kestrel.requests) == 1
        first_body = capture_kestrel.requests[0][3]
        assert len(first_body["zones"]) == 50
        _validate_kestrel_privacy_offer(first_body)
        assert len(rig.engine.privacy.status("default")["offered"]) == 50

        capture_kestrel.requests.clear()
        rig.engine.privacy.sync("default")
        assert len(capture_kestrel.requests) == 1
        second_body = capture_kestrel.requests[0][3]
        assert len(second_body["zones"]) == 5
        _validate_kestrel_privacy_offer(second_body)
        assert len(rig.engine.privacy.status("default")["offered"]) == 55

        # Delete all 55: first sync retracts 50, second retracts remaining 5
        capture_kestrel.requests.clear()
        rig.world.server.web._zones[rig.cam.mac] = []
        rig.engine.privacy.sync("default")
        assert len(capture_kestrel.requests) == 1
        retract_1 = capture_kestrel.requests[0][3]
        assert len(retract_1["retract"]) == 50
        _validate_kestrel_privacy_offer(retract_1)
        assert len(rig.engine.privacy.status("default")["offered"]) == 5

        capture_kestrel.requests.clear()
        rig.engine.privacy.sync("default")
        assert len(capture_kestrel.requests) == 1
        retract_2 = capture_kestrel.requests[0][3]
        assert len(retract_2["retract"]) == 5
        _validate_kestrel_privacy_offer(retract_2)
        assert rig.engine.privacy.status("default")["offered"] == []
    finally:
        rig.close()


def test_zone_id_and_coordinates_edge_cases() -> None:
    cases = [
        {"name": "A" * 100, "preset": 99999, "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2},
        {"name": "   ---   ", "preset": 1, "x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5},
        {"name": "café / yard #2", "preset": 3, "x": -0.2, "y": 0.8, "w": 0.5, "h": 0.5},
    ]
    for z in cases:
        zid = zone_id(z)
        assert _KESTREL_ID_RE.match(zid), zid
        mname = mask_name(zid)
        assert mname == _kestrel_mask_name(zid)
        assert mname.startswith("rv_osprey_")
        pts = parse_coords(coordinates(z))
        assert is_valid(pts), (z, pts)


def test_privacy_offer_missing_token_file_refuses_cleanly(tmp_path: Path, capture_kestrel: _CaptureKestrel) -> None:
    rig = Rig(
        tmp_path,
        mode="off",
        world={"night": False, "glare": None},
        survey={
            "frigate": {
                "url": "http://127.0.0.1:1",
                "camera": "ptz",
                "offer_url": capture_kestrel.url,
                "offer_token_file": str(tmp_path / "does-not-exist"),
            },
            "schedule": None,
        },
    )
    try:
        rig.world.server.web._zones[rig.cam.mac] = [privacy.Zone("Window", 1, 0.1, 0.1, 0.2, 0.2)]
        with pytest.raises(PrivacyRefused, match="token file"):
            rig.engine.privacy.sync("default")
        assert capture_kestrel.requests == []
    finally:
        rig.close()
