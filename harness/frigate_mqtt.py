"""Replay a Frigate MQTT script against a broker, for testing Assist without Frigate.

The script is JSON lines: ``{"at": 0.5, "topic": "ptz/ptz_autotracker/active", "payload": "ON"}``. ``at`` is
seconds from the start, ``topic`` is relative to ``--prefix`` (default ``frigate``), and ``payload`` is text or
an object (sent as JSON), for example a ``frigate/events`` message with ``type`` new, update or end::

    python3 frigate_mqtt.py --broker 127.0.0.1:1883 script.jsonl

Pair it with ``fakefrigate.py`` (the config API) and a simulated camera. A development tool; not shipped.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterable
from typing import Any


def replay(client: Any, lines: Iterable[str], prefix: str = "frigate", speed: float = 1.0,
           sleep: Any = time.sleep, clock: Any = time.monotonic) -> int:
    """Publish each line at its ``at`` time (divided by ``speed``). Returns how many were sent."""
    start, sent = clock(), 0
    for line in lines:
        if not line.strip():
            continue
        item = json.loads(line)
        wait = float(item.get("at", 0)) / speed - (clock() - start)
        if wait > 0:
            sleep(wait)
        payload = item["payload"]
        client.publish(f"{prefix}/{item['topic']}", payload if isinstance(payload, str) else json.dumps(payload))
        sent += 1
    return sent


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("script")
    parser.add_argument("--broker", default="127.0.0.1:1883")
    parser.add_argument("--prefix", default="frigate")
    parser.add_argument("--speed", type=float, default=1.0)
    args = parser.parse_args(argv)
    import paho.mqtt.client as mqtt

    host, _, port = args.broker.partition(":")
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)  # type: ignore[attr-defined]
    client.connect(host, int(port or 1883))
    client.loop_start()
    try:
        with open(args.script, encoding="utf-8") as handle:
            sent = replay(client, handle, args.prefix, args.speed)
    finally:
        client.loop_stop()
        client.disconnect()
    print(f"frigate_mqtt: sent {sent} messages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
