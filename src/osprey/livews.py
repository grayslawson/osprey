"""Live H.264 for the browser over a WebSocket, decoded there with WebCodecs.

Each viewer subscribes to the track's own frames, so nothing is re-encoded and a second tab costs a
queue, not a process. A slow viewer drops to the next keyframe. The first message is JSON
(``{"codec": "avc1.64001f"}``); every later one is binary: one byte, 1 for a keyframe, then the
frame time in microseconds (8 bytes, big endian), then the frame as Annex B.
"""

from __future__ import annotations

import json
import select
import threading
from typing import Any, Final
from urllib.parse import urlsplit

from . import media
from . import videofmt
from unifiwire import ws

MAX_CLIENTS: Final = 8
IDLE_SEC: Final = 15.0
MAX_CLIENT_BYTES: Final = 64 * 1024
START: Final = b"\x00\x00\x00\x01"

_clients = 0
_lock = threading.Lock()


class Refused(Exception):
    """The upgrade cannot be accepted; the message is for the operator."""


def why_not(stream: media.Stream | None) -> str | None:
    if stream is None or stream.codec_id is None:
        return "this track is not streaming yet"
    if stream.fmt is not videofmt.H264:
        return "this track is H.265; the browser needs H.264 (set the track's codec to h264 in Settings)"
    return None if stream.ready else "this track is not streaming yet"


def accept_key(headers: Any) -> str:
    """The client's Sec-WebSocket-Key, after the checks that keep other sites out."""
    if "websocket" not in headers.get("Upgrade", "").lower() or headers.get("Sec-WebSocket-Version") != "13":
        raise Refused("not a WebSocket upgrade")
    origin = headers.get("Origin")
    hosts = {headers.get("Host", ""), headers.get("X-Forwarded-Host", "")}
    if origin and urlsplit(origin).netloc not in hosts:  # another page, even on this machine, may not watch
        raise Refused("cross-site WebSocket refused")
    key = headers.get("Sec-WebSocket-Key", "")
    if not key:
        raise Refused("no WebSocket key")
    return str(key)


def annexb(frame: media.VideoFrame, parameters: Any) -> bytes:
    body = b"".join(START + unit for unit in frame.units)
    return (parameters.as_annex_b() + body) if frame.keyframe else body


def serve(h: Any, stream: media.Stream, key: str) -> None:
    """Run one viewer until it leaves or the stream stops. Writes the 101 itself."""
    global _clients
    with _lock:
        if _clients >= MAX_CLIENTS:
            raise Refused("too many live viewers")
        _clients += 1
    sub = stream.subscribe(wait_for_keyframe=True)
    h.close_connection = True
    try:
        sock = h.connection
        h.wfile.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Accept: {ws.accept_key(key)}\r\n\r\n").encode("ascii"))
        h.wfile.flush()
        profile = getattr(stream.parameters, "profile_level_id", "")
        ws.send(sock, json.dumps({"codec": f"avc1.{profile}"}).encode(), ws.Opcode.TEXT)
        reader, received, quiet = ws.FrameReader(), 0, 0.0
        while True:
            frame = sub.take(1.0)
            if select.select([sock], [], [], 0)[0]:
                chunk = sock.recv(4096)
                received += len(chunk)
                if not chunk or received > MAX_CLIENT_BYTES or any(f.opcode == ws.Opcode.CLOSE for f in reader.feed(chunk)):
                    return
            if not isinstance(frame, media.VideoFrame):
                quiet += 1.0 if frame is None else 0.0
                if quiet > IDLE_SEC:
                    return
                continue
            quiet = 0.0
            payload = annexb(frame, stream.parameters)
            ws.send(sock, bytes([1 if frame.keyframe else 0]) + (frame.timestamp * 1000).to_bytes(8, "big") + payload)
    except OSError:
        pass
    finally:
        stream.unsubscribe(sub)
        with _lock:
            _clients -= 1
