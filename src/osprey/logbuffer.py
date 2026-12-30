"""Bounded in-memory application log records for the operator console.

The console is intentionally not a replacement for the deployment's journal or
container logs.  This small ring buffer gives an operator enough recent context
to diagnose a disconnected camera without reading from the host filesystem.
Records are copied after formatting, redacted, and capped so a noisy client
cannot grow Osprey's memory indefinitely.
"""

from __future__ import annotations

import logging
import re
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Final

DEFAULT_LIMIT: Final = 500
MAX_MESSAGE_BYTES: Final = 4096

# Do not expose common credential-bearing fields in the browser response.  The
# application should never log these values, but defence in depth matters when
# a dependency includes a request URL or exception text in a log message.
_AUTH_HEADER = re.compile(
    r"(?i)\b(authorization)(\s*[:=]\s*)([\"']?)(?:(bearer|basic)\s+([^\"'\s,;}\]]+)|(digest)\s+[^;\r\n}]+)(\3)"
)
_SECRET = re.compile(
    r"(?i)\b(password|passwd|secret|token|authorization|cookie)\b"
    r"(\s*[:=]\s*)(?:\"([^\"]*)\"|'([^']*)'|([^\s,;}\]]+))"
)
_URI_CREDENTIALS = re.compile(r"(?i)(://[^/\s:@]+:)[^@\s]+(@)")


def _redact_secret(match: re.Match[str]) -> str:
    key, sep, dbl, sgl, _bare = match.groups()
    if dbl is not None:
        return f'{key}{sep}"[redacted]"'
    if sgl is not None:
        return f"{key}{sep}'[redacted]'"
    return f"{key}{sep}[redacted]"


def _redact_auth(match: re.Match[str]) -> str:
    key, sep, quote, scheme, _tok, digest, _end = match.groups()
    label = f"{scheme or digest} " if (scheme or digest) else ""
    return f"{key}{sep}{quote}{label}[redacted]{quote}"


def redact(message: str) -> str:
    """Remove values following credential-like keys and bound the result."""
    safe = _AUTH_HEADER.sub(_redact_auth, message)
    safe = _SECRET.sub(_redact_secret, safe)
    safe = _URI_CREDENTIALS.sub(r"\1[redacted]\2", safe)
    return safe.encode("utf-8", "replace")[:MAX_MESSAGE_BYTES].decode(
        "utf-8", "ignore"
    )


class LogBuffer(logging.Handler):
    """A thread-safe ring handler suitable for a read-only diagnostics API."""

    def __init__(self, max_records: int = DEFAULT_LIMIT) -> None:
        super().__init__(level=logging.INFO)
        self._records: deque[dict[str, object]] = deque(maxlen=max_records)
        self._lock = threading.Lock()
        # Monotonic per-buffer sequence so live viewers (SSE) can resume with
        # Last-Event-ID instead of re-reading the whole window.
        self._seq = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = redact(record.getMessage())
            if record.exc_info:
                # Include only the exception type/message; full tracebacks belong
                # in the deployment journal and may contain sensitive paths.
                exc = record.exc_info[1]
                if exc is not None:
                    message = redact(f"{message}: {type(exc).__name__}: {exc}")
            entry = {
                "timestamp": datetime.fromtimestamp(
                    record.created, tz=timezone.utc
                ).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "epoch": round(record.created, 3),
                "level": record.levelname,
                "logger": record.name,
                "message": message,
            }
            with self._lock:
                self._seq += 1
                entry["seq"] = self._seq
                self._records.append(entry)
        except Exception:  # pragma: no cover - logging must never break callers
            self.handleError(record)

    def entries(self, limit: int = 100, minimum: int = logging.INFO) -> list[dict[str, object]]:
        """Return newest records first, optionally filtering by severity."""
        limit = max(1, min(limit, DEFAULT_LIMIT))
        with self._lock:
            records = [
                dict(entry)
                for entry in self._records
                if logging._nameToLevel.get(str(entry["level"]), logging.INFO)
                >= minimum
            ]
        return list(reversed(records[-limit:]))

    def since(self, seq: int, minimum: int = logging.INFO,
              limit: int = 100) -> list[dict[str, object]]:
        """Return records newer than ``seq``, oldest first, for live streams."""
        limit = max(1, min(limit, DEFAULT_LIMIT))
        with self._lock:
            records = [
                dict(entry)
                for entry in self._records
                if int(str(entry.get("seq", 0))) > seq
                and logging._nameToLevel.get(str(entry["level"]), logging.INFO) >= minimum
            ]
        return records[-limit:]

    def before(self, seq: int, limit: int = 100,
               minimum: int = logging.INFO) -> list[dict[str, object]]:
        """Return up to ``limit`` records older than ``seq``, newest first."""
        limit = max(1, min(limit, DEFAULT_LIMIT))
        with self._lock:
            records = [
                dict(entry)
                for entry in self._records
                if int(str(entry.get("seq", 0))) < seq
                and logging._nameToLevel.get(str(entry["level"]), logging.INFO) >= minimum
            ]
        return list(reversed(records[-limit:]))

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def summary(self) -> dict[str, int]:
        """Return counts useful for an alert badge without exposing log text."""
        with self._lock:
            warning = sum(
                logging._nameToLevel.get(str(e["level"]), logging.INFO)
                >= logging.WARNING
                for e in self._records
            )
            errors = sum(
                logging._nameToLevel.get(str(e["level"]), logging.INFO)
                >= logging.ERROR
                for e in self._records
            )
        return {"warnings": warning, "errors": errors}


BUFFER = LogBuffer()


def install() -> LogBuffer:
    """Attach the shared buffer once and return it for dependency injection."""
    root = logging.getLogger()
    if BUFFER not in root.handlers:
        root.addHandler(BUFFER)
    return BUFFER
