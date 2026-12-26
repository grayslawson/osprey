"""Live H.264 over a WebSocket: handshake, framing, refusals and clean-up. No camera or browser."""

from __future__ import annotations

import json
import socket
import threading
from types import SimpleNamespace

import pytest

from osprey import livews
from osprey import media
from osprey import videofmt
from unifiwire import avc, ws

SPS = bytes([0x67, 0x64, 0x00, 0x1F, 0xAC])
PPS = bytes([0x68, 0xEE, 0x3C, 0x80])


def a_stream(*, h264: bool = True, ready: bool = True) -> media.Stream:
    stream = media.Stream(name="video1", codec_id=(videofmt.H264 if h264 else videofmt.H265).codec_id)
    if h264:
        stream.fmt = videofmt.H264
        stream.parameters = avc.ParameterSets(sps=SPS if ready else b"", pps=PPS if ready else b"")
    return stream


def test_refusals_say_why() -> None:
    assert "not streaming" in (livews.why_not(None) or "")
    assert "not streaming" in (livews.why_not(a_stream(ready=False)) or "")
    assert "H.265" in (livews.why_not(a_stream(h264=False)) or "")
    assert livews.why_not(a_stream()) is None


@pytest.mark.parametrize("headers", [
    {"Upgrade": "h2c"},
    {"Upgrade": "websocket", "Sec-WebSocket-Version": "13"},
    {"Upgrade": "websocket", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "k", "Origin": "http://evil.example",
     "Host": "osprey.lan:8000"},
])
def test_the_upgrade_is_checked(headers: dict[str, str]) -> None:
    with pytest.raises(livews.Refused):
        livews.accept_key(headers)


def test_the_same_origin_is_accepted() -> None:
    headers = {"Upgrade": "websocket", "Sec-WebSocket-Version": "13", "Sec-WebSocket-Key": "k",
               "Origin": "http://osprey.lan:8000", "Host": "osprey.lan:8000"}
    assert livews.accept_key(headers) == "k"


def test_a_viewer_gets_the_codec_then_annex_b_frames_and_leaves_cleanly() -> None:
    stream = a_stream()
    server_end, client = socket.socketpair()
    handler = SimpleNamespace(connection=server_end, wfile=server_end.makefile("wb"), close_connection=False)
    done = threading.Thread(target=livews.serve, args=(handler, stream, "dGhlIHNhbXBsZSBub25jZQ=="), daemon=True)
    done.start()
    reader, frames, buffer = ws.FrameReader(), [], b""
    client.settimeout(5)
    while b"\r\n\r\n" not in buffer:
        buffer += client.recv(4096)
    head, _, rest = buffer.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 101") and b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in head
    while stream.subscriber_count == 0:
        pass
    key = media.VideoFrame(timestamp=40, units=[bytes([0x65, 1, 2])], keyframe=True)
    delta = media.VideoFrame(timestamp=80, units=[bytes([0x41, 3])], keyframe=False)
    for item in (delta, key, delta):  # the first delta is dropped: a viewer starts on a keyframe
        for subscriber in stream._subscribers:
            subscriber.offer(item)
    frames.extend(reader.feed(rest))
    while len(frames) < 3:
        frames.extend(reader.feed(client.recv(65536)))
    assert json.loads(frames[0].payload) == {"codec": "avc1.64001f"}
    first, second = frames[1].payload, frames[2].payload
    assert first[0] == 1 and int.from_bytes(first[1:9], "big") == 40_000
    assert first[9:] == b"\x00\x00\x00\x01" + SPS + b"\x00\x00\x00\x01" + PPS + b"\x00\x00\x00\x01" + bytes([0x65, 1, 2])
    assert second[0] == 0 and second[9:] == b"\x00\x00\x00\x01" + bytes([0x41, 3])
    client.sendall(ws.encode_frame(b"", ws.Opcode.CLOSE, mask=True))
    done.join(5)
    assert not done.is_alive() and stream.subscriber_count == 0
    client.close()


def test_too_many_viewers_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(livews, "_clients", livews.MAX_CLIENTS)
    with pytest.raises(livews.Refused):
        livews.serve(SimpleNamespace(), a_stream(), "k")


def test_the_api_refuses_h265_with_a_reason() -> None:
    from http import HTTPStatus
    from test_webapi import Client, make
    from osprey import onvif
    service, _ = make()
    service.backend.video_stream = lambda _t: a_stream(h264=False)
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        status, body = Client(server).json("GET", "/api/v1/cameras/default/live")
        assert status == HTTPStatus.CONFLICT and body["error"]["code"] == "no_live" and "H.265" in body["error"]["message"]
    finally:
        server.stop()


def test_comma_separated_forwarded_host_and_empty_origin_checks() -> None:
    headers = {
        "Upgrade": "websocket",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
        "Origin": "https://cam.example.test",
        "Host": "127.0.0.1:8000",
        "X-Forwarded-Host": "cam.example.test, proxy.internal",
    }
    assert livews.accept_key(headers) == "dGhlIHNhbXBsZSBub25jZQ=="
    with pytest.raises(livews.Refused):
        livews.accept_key({
            "Upgrade": "websocket",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
            "Origin": "null",
            "Host": "",
        })
    with pytest.raises(livews.Refused):
        livews.accept_key({
            "Upgrade": "websocket",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "é",
        })


def test_subscribe_error_does_not_leak_client_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(livews, "_clients", 0)
    stream = a_stream()

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("boom")

    monkeypatch.setattr(stream, "subscribe", boom)
    livews.serve(SimpleNamespace(close_connection=False), stream, "dGhlIHNhbXBsZSBub25jZQ==")
    assert livews._clients == 0


def test_ping_gets_pong_and_negative_timestamp_is_clamped() -> None:
    stream = a_stream()
    server_end, client = socket.socketpair()
    handler = SimpleNamespace(connection=server_end, wfile=server_end.makefile("wb"), close_connection=False)
    done = threading.Thread(target=livews.serve, args=(handler, stream, "dGhlIHNhbXBsZSBub25jZQ=="), daemon=True)
    done.start()
    reader, frames, buffer = ws.FrameReader(), [], b""
    client.settimeout(5)
    while b"\r\n\r\n" not in buffer:
        buffer += client.recv(4096)
    _, _, rest = buffer.partition(b"\r\n\r\n")
    while stream.subscriber_count == 0:
        pass
    client.sendall(ws.encode_frame(b"hi", ws.Opcode.PING, mask=True))
    key = media.VideoFrame(timestamp=-5, units=[bytes([0x65, 1, 2])], keyframe=True)
    for subscriber in stream._subscribers:
        subscriber.offer(key)
    frames.extend(reader.feed(rest))
    while len(frames) < 3:
        frames.extend(reader.feed(client.recv(65536)))
    assert json.loads(frames[0].payload) == {"codec": "avc1.64001f"}
    pongs = [f for f in frames if f.opcode == ws.Opcode.PONG]
    binary = [f for f in frames if f.opcode == ws.Opcode.BINARY]
    assert pongs and pongs[0].payload == b"hi"
    assert binary and binary[0].payload[0] == 1 and int.from_bytes(binary[0].payload[1:9], "big") == 0
    client.sendall(ws.encode_frame(b"", ws.Opcode.CLOSE, mask=True))
    done.join(5)
    assert not done.is_alive() and stream.subscriber_count == 0
    client.close()


def test_missing_parameters_returns_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(livews, "_clients", 0)
    stream = a_stream()
    stream.parameters = None  # type: ignore[assignment]
    server_end, client = socket.socketpair()
    handler = SimpleNamespace(connection=server_end, wfile=server_end.makefile("wb"), close_connection=False)
    done = threading.Thread(target=livews.serve, args=(handler, stream, "dGhlIHNhbXBsZSBub25jZQ=="), daemon=True)
    done.start()
    client.settimeout(5)
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = client.recv(4096)
        if not chunk:
            break
        data += chunk
    done.join(5)
    assert not done.is_alive() and stream.subscriber_count == 0 and livews._clients == 0
    client.close()
