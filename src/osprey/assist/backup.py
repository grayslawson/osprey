"""Export and restore Assist's settings and learning (not its pictures or its log).

What is kept: the master switch and capability modes (``kv``), the learned ISP profiles and
lever ladders, the baselines, and Survey's learned heat map. Frames, decisions, runs, maps and
captures are not: they are large, they hold pictures, and Survey can run again.

Restore is all or nothing: the whole document is checked against the live schema first, then
written in one SQLite transaction that rolls back on any error.
"""

from __future__ import annotations

import json
from typing import Any, Final

from .store import Store

TABLES: Final = ("kv", "profiles", "levers", "baselines", "survey_heat")
MAX_ROWS: Final = 100_000


class BackupError(ValueError):
    pass


def _columns(store: Store, table: str) -> list[str]:
    return [r["name"] for r in store._fetchall(f"PRAGMA table_info({table})")]  # noqa: S608 - fixed names


def export(store: Store) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for table in TABLES:
        columns = _columns(store, table)
        if columns:  # survey_heat only exists once Survey has started
            rows = store._fetchall(f"SELECT * FROM {table}")  # noqa: S608
            tables[table] = {"columns": columns, "rows": [list(r) for r in rows]}
    return {"tables": tables}


def _check(store: Store, doc: object) -> dict[str, Any]:
    tables = doc.get("tables") if isinstance(doc, dict) else None
    if not isinstance(tables, dict) or not set(tables) <= set(TABLES):
        raise BackupError("the Assist part of the backup is not recognised")
    rows_total = 0
    for table, body in tables.items():
        live = _columns(store, table)
        if not live or not isinstance(body, dict) or body.get("columns") != live:
            raise BackupError(f"Assist table {table} does not match this version")
        rows = body.get("rows")
        if not isinstance(rows, list):
            raise BackupError(f"Assist table {table} has no rows")
        rows_total += len(rows)
        for row in rows:
            if (not isinstance(row, list) or len(row) != len(live)
                    or not all(v is None or (isinstance(v, (str, int, float)) and not isinstance(v, bool)) for v in row)):
                raise BackupError(f"Assist table {table} has a malformed row")
            if table == "kv" and (row[0] is None or row[1] is None):
                raise BackupError("Assist table kv has a malformed row")
    if rows_total > MAX_ROWS:
        raise BackupError("the Assist part of the backup is too large")
    return tables


def restore(store: Store, doc: object, *, dry_run: bool = False) -> dict[str, int]:
    tables = _check(store, doc)
    counts = {table: len(body["rows"]) for table, body in tables.items()}
    if dry_run:
        return counts
    with store._lock:
        store._db.execute("BEGIN IMMEDIATE")
        try:
            for table, body in tables.items():
                store._db.execute(f"DELETE FROM {table}")  # noqa: S608
                marks = ",".join("?" * len(body["columns"]))
                store._db.executemany(f"INSERT INTO {table} VALUES({marks})", body["rows"])  # noqa: S608
            store._db.execute("COMMIT")
        except Exception:
            store._db.execute("ROLLBACK")
            raise
    return counts


def dumps(doc: object) -> bytes:
    return json.dumps(doc, separators=(",", ":")).encode()
