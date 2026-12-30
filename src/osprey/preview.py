"""The browser's live picture: one FFmpeg per camera, shared by every viewer.

FFmpeg reads the camera's own RTSP track, makes a small stream of JPEGs, and this hub hands
each viewer the newest one. A slow viewer skips frames; it never slows the others or the camera.
The process starts with the first viewer and ends with the last.
"""

from __future__ import annotations

import logging
import re
import subprocess
import threading
from contextlib import suppress
from typing import Final

MAX_VIEWERS: Final = 8
READ_SIZE: Final = 64 * 1024
MAX_FRAME: Final = 4 * 1024 * 1024
MAX_STDERR_BYTES: Final = 4096
_SOI, _EOI = b"\xff\xd8", b"\xff\xd9"
_CREDENTIAL_RE: Final = re.compile(r"(rtsp://)[^@\s]+@", re.IGNORECASE)
log = logging.getLogger("osprey.preview")


class Viewer:
    """Holds only the newest frame it has not been given yet."""

    def __init__(self, feed: "_Feed") -> None:
        self._feed = feed
        self._cond = threading.Condition()
        self._frame: bytes | None = None
        self.closed = False

    def offer(self, frame: bytes) -> None:
        with self._cond:
            self._frame = frame
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify()

    def next(self, timeout: float = 5.0) -> bytes | None:
        """The newest frame, or None when the feed ended or nothing came within ``timeout``."""
        with self._cond:
            if self._frame is None and not self.closed:
                self._cond.wait(timeout)
            frame, self._frame = self._frame, None
            return frame

    def leave(self) -> None:
        self._feed.leave(self)


class _Feed:
    def __init__(self, hub: "PreviewHub", key: str, process: "subprocess.Popen[bytes]") -> None:
        self.hub, self.key, self.process = hub, key, process
        self.viewers: list[Viewer] = []
        self._stopped_by_us = False
        self._stderr_tail = bytearray()
        self._stderr_lock = threading.Lock()
        self._stderr_thread: threading.Thread | None = None
        if getattr(self.process, "stderr", None) is not None:
            self._stderr_thread = threading.Thread(
                target=self._drain_stderr, name=f"preview-err-{key}", daemon=True
            )
            self._stderr_thread.start()
        threading.Thread(target=self._read, name=f"preview-{key}", daemon=True).start()

    def _drain_stderr(self) -> None:
        err = getattr(self.process, "stderr", None)
        if err is None:
            return
        while True:
            try:
                chunk = err.read1(4096) if hasattr(err, "read1") else err.read(4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            with self._stderr_lock:
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > MAX_STDERR_BYTES:
                    del self._stderr_tail[:-MAX_STDERR_BYTES]

    def _log_failure(self) -> None:
        if self._stopped_by_us:
            return
        code = self.process.poll()
        if code is None:
            try:
                code = self.process.wait(timeout=0.5)
            except (subprocess.TimeoutExpired, OSError):
                return
        if not code:
            return
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=0.2)
        with self._stderr_lock:
            tail = self._stderr_tail.decode("utf-8", errors="replace").strip()
        tail = _CREDENTIAL_RE.sub(r"\1[redacted]@", tail)
        log.warning("preview ffmpeg for %s exited with status %s%s",
                    self.key, code, f": {tail}" if tail else "")

    def _read(self) -> None:
        buffer = bytearray()
        out = self.process.stdout
        assert out is not None
        while True:
            try:
                chunk = out.read1(READ_SIZE) if hasattr(out, "read1") else out.read(READ_SIZE)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            buffer.extend(chunk)
            # ffmpeg's mjpeg never contains FFD9 inside a picture (FF is escaped in the data).
            while (end := buffer.find(_EOI)) >= 0:
                frame = bytes(buffer[: end + 2])
                del buffer[: end + 2]
                start = frame.rfind(_SOI)
                if start >= 0:
                    self.publish(frame[start:])
            if len(buffer) > MAX_FRAME:
                buffer.clear()
        self._log_failure()
        self.hub.finish(self)

    def publish(self, frame: bytes) -> None:
        with self.hub.lock:
            viewers = list(self.viewers)
        for viewer in viewers:
            viewer.offer(frame)

    def leave(self, viewer: Viewer) -> None:
        with self.hub.lock:
            if viewer in self.viewers:
                self.viewers.remove(viewer)
            last = not self.viewers
            if last and self.hub.feeds.get(self.key) is self:
                del self.hub.feeds[self.key]
        if last:
            self._stopped_by_us = True
            self.hub.stop(self.process)


class PreviewHub:
    def __init__(self, processes: "set[subprocess.Popen[bytes]]", max_viewers: int = MAX_VIEWERS) -> None:
        self.lock = threading.Lock()
        self.feeds: dict[str, _Feed] = {}
        self.processes = processes  # the server stops these on shutdown
        self.max_viewers = max_viewers

    def join(self, key: str, argv: list[str]) -> Viewer | None:
        """A viewer on this camera's feed, or None when it is full. OSError if FFmpeg will not start."""
        with self.lock:
            feed = self.feeds.get(key)
            if feed is not None and len(feed.viewers) >= self.max_viewers:
                return None
            if feed is None:
                process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE)  # noqa: S603
                self.processes.add(process)
                feed = self.feeds[key] = _Feed(self, key, process)
            viewer = Viewer(feed)
            feed.viewers.append(viewer)
            return viewer

    def finish(self, feed: _Feed) -> None:
        """FFmpeg ended: every viewer's stream ends too."""
        with self.lock:
            if self.feeds.get(feed.key) is feed:
                del self.feeds[feed.key]
            viewers = list(feed.viewers)
        for viewer in viewers:
            viewer.close()
        self.stop(feed.process)

    def stop(self, process: "subprocess.Popen[bytes]") -> None:
        with self.lock:
            self.processes.discard(process)
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                with suppress(subprocess.TimeoutExpired, OSError):
                    process.wait(timeout=1)
        for pipe in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
            if pipe is not None:
                with suppress(OSError, ValueError):
                    pipe.close()
