"""Write Osprey Assist's config for the Home Assistant app.

Run by run.sh as root before Assist starts, only when the ``assist`` option is on.
Layers, lowest first: the app's own defaults, the MQTT broker the Supervisor
offers (``services: mqtt:want``), then the user's ``/config/osprey-assist.json``
(the app's config folder), which wins key by key. Prints nothing secret.

Usage: assist-config.py OPTIONS_JSON STATE_DIR OSPREY_STATE_DIR
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from pathlib import Path
from typing import Any

USER_FILE = Path(os.environ.get("OSPREY_ASSIST_USER_CONFIG", "/config/osprey-assist.json"))
SUPERVISOR = os.environ.get("OSPREY_SUPERVISOR_URL", "http://supervisor")


def merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in over.items():
        out[key] = merge(out[key], value) if isinstance(value, dict) and isinstance(out.get(key), dict) else value
    return out


def supervisor_mqtt() -> dict[str, Any] | None:
    token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not token:
        return None
    request = urllib.request.Request(f"{SUPERVISOR}/services/mqtt", headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:  # noqa: S310 - the Supervisor's fixed address
            data = json.load(reply).get("data")
    except (OSError, ValueError):
        return None  # no broker offered: MQTT stays off, the console and the approvals there still work
    return data if isinstance(data, dict) and data.get("host") else None


def build(options: dict[str, Any], state: Path, osprey_state: Path) -> dict[str, Any]:
    port = int(options.get("onvif_port") or 8000)
    config: dict[str, Any] = {
        "enabled": True,
        "storage": {"dir": str(state / "data")},
        "osprey": {"url": f"http://127.0.0.1:{port}", "token_file": str(osprey_state / "assist-token")},
    }
    broker = supervisor_mqtt()
    if broker:
        notify: dict[str, Any] = {"broker": {"host": str(broker["host"]), "port": int(broker.get("port") or 1883),
                                             "tls": bool(broker.get("ssl"))}}
        if broker.get("username"):
            secret = state / "mqtt-password"
            secret.write_text(str(broker.get("password") or ""), encoding="utf-8")
            secret.chmod(0o600)
            notify["broker"].update(username=str(broker["username"]), password_file=str(secret))
        config["notify"] = notify
    else:
        config["notify"] = {"mqtt": False}
    if USER_FILE.is_file():
        user = json.loads(USER_FILE.read_text(encoding="utf-8"))
        if not isinstance(user, dict):
            raise ValueError(f"{USER_FILE} must hold a JSON object")
        config = merge(config, user)
    return config


def main(argv: list[str]) -> int:
    options_file, state, osprey_state = argv
    options = json.loads(Path(options_file).read_text(encoding="utf-8"))
    out = Path(state)
    out.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    try:
        config = build(options, out, Path(osprey_state))
    except (OSError, ValueError) as exc:
        print(f"Osprey Assist: {exc}", file=sys.stderr)
        return 1
    (out / "osprey-assist.json").write_text(json.dumps(config, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
