"""Browser checks of the operator console with Playwright. Opt-in: skipped unless Playwright and a
Chrome/Chromium are installed (``OSPREY_BROWSER`` names the executable); the live video check also
needs ``ffmpeg`` with libx264 to make a test clip. Run with
``pip install playwright && python3 -m pytest tests/test_ui_browser.py``.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import browsers

sync_api = browsers.sync_api

pytestmark = browsers.require(ffmpeg=True)

from osprey import media  # noqa: E402
from osprey import onvif  # noqa: E402
from osprey import videofmt  # noqa: E402
from test_webapi import make  # noqa: E402
from unifiwire import avc  # noqa: E402

START = b"\x00\x00\x00\x01"


def h264_access_units(tmp: Path) -> list[list[bytes]]:
    """A 3 second test clip as lists of NAL units per picture (parameter sets split off first)."""
    ffmpeg = browsers.FFMPEG or "ffmpeg"
    clip = tmp / "t.h264"
    subprocess.run([ffmpeg, "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10", "-t", "3",
                    "-c:v", "libx264", "-profile:v", "baseline", "-g", "10", "-bsf:v", "h264_mp4toannexb",
                    "-f", "h264", str(clip)], check=True)
    nals = [n for n in re.split(rb"\x00\x00\x00\x01|\x00\x00\x01", clip.read_bytes()) if n]
    pictures: list[list[bytes]] = []
    for nal in nals:
        kind = nal[0] & 0x1F
        if kind in (7, 8):
            pictures.append([nal]) if kind == 7 and not pictures else pictures[0].append(nal)
        elif kind in (1, 5):
            pictures.append([nal])
        else:
            pictures[-1].append(nal)
    return pictures


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Any]:
    service, recorder = make()
    stream = media.Stream(name="video1", codec_id=videofmt.H264.codec_id, fmt=videofmt.H264)
    service.backend.video_stream = lambda _t: stream
    server = onvif.OnvifServer(service, port=0)
    server.start()
    try:
        yield server, recorder.camera, stream, tmp_path
    finally:
        server.stop()


@pytest.fixture
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as p:
        b = browsers.launch(p)
        yield b
        b.close()


def test_two_tabs_watch_live_video_decoded_in_the_browser(served: Any, browser: Any) -> None:
    server, camera, stream, tmp = served
    pictures = h264_access_units(tmp)
    params = [n for n in pictures[0] if n[0] & 0x1F in (7, 8)]
    stream.parameters = avc.ParameterSets(sps=params[0], pps=params[1])
    stop = threading.Event()

    def feed() -> None:
        index = 0
        while not stop.is_set():
            units = [n for n in pictures[index % len(pictures)] if n[0] & 0x1F not in (7, 8)]
            key = bool(units) and units[0][0] & 0x1F == 5
            with stream._lock:
                subs = list(stream._subscribers)
            for sub in subs:
                sub.offer(media.VideoFrame(timestamp=index * 100, units=units, keyframe=key))
            index += 1
            time.sleep(0.1)

    threading.Thread(target=feed, daemon=True).start()
    try:
        tabs = []
        for _ in range(2):
            tab = browser.new_page()
            tab.goto(f"http://127.0.0.1:{server.port}/#/live")
            tab.locator("canvas.video").wait_for(timeout=10_000)
            tabs.append(tab)
        for tab in tabs:
            # testsrc2 is colourful: a decoded picture has many distinct pixels, a blank canvas has one.
            tab.wait_for_function("""() => {
                const c = document.querySelector('canvas.video');
                if (!c || !c.width) return false;
                const d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                const seen = new Set();
                for (let i = 0; i < d.length; i += 4000) seen.add(d[i] + ',' + d[i + 1] + ',' + d[i + 2]);
                return seen.size > 5;
            }""", timeout=10_000)

        # WebCodecs diagnostics HUD toggle is off by default and shows live metrics when toggled on.
        first = tabs[0]
        stats_btn = first.get_by_role("button", name="Show decoder diagnostics")
        assert stats_btn.get_attribute("aria-pressed") == "false"
        assert first.locator(".stats-panel").count() == 0
        stats_btn.click()
        panel = first.locator(".stats-panel")
        panel.wait_for()
        first.get_by_role("button", name="Hide decoder diagnostics").wait_for()
        for label in ("FPS", "Bitrate", "Queue", "Dropped"):
            assert label in panel.inner_text()
        first.wait_for_function("""() => {
            const dds = Array.from(document.querySelectorAll('.stats-panel dd')).map((el) => el.textContent.trim());
            return dds.length === 4 && dds[0] !== '—';
        }""", timeout=5_000)
        first.get_by_role("button", name="Hide decoder diagnostics").click()
        panel.wait_for(state="detached")
    finally:
        stop.set()


def test_live_ws_false_skips_websocket_immediately(served: Any, browser: Any) -> None:
    server, _camera, _stream, _tmp = served
    orig_state = server.web.state

    def patched_state(camera_id: str, services: Any) -> dict[str, Any]:
        doc: dict[str, Any] = dict(orig_state(camera_id, services))
        media_doc = dict(doc.get("media") or {})
        media_doc["preview"] = media_doc.get("preview") or "preview/video1"
        media_doc["live_ws"] = False
        doc["media"] = media_doc
        return doc

    server.web.state = patched_state
    ws_attempts: list[str] = []
    try:
        tab = browser.new_page()
        tab.on("websocket", lambda ws: ws_attempts.append(ws.url))
        tab.goto(f"http://127.0.0.1:{server.port}/#/live")
        tab.locator("img.video").wait_for(timeout=5_000)
        assert tab.locator("canvas.video").count() == 0
        assert ws_attempts == []
        tab.close()
    finally:
        server.web.state = orig_state
