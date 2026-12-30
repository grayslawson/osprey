"""Survey's records: runs, captures, proposals, learned heat and a short position log, and the maps.

SQLite rows live in the same database as the rest of Assist; the raw captures live in ``<state>/survey/<run id>/``. The
maps (a JSON record plus ``panorama.jpg``, ``labels.png`` and ``overlay.png``) are raptor-vision's ``MapStore`` under
``<state>/survey-maps/``, which also keeps only the newest ``keep_maps`` of a camera and kind. A map's id here stays a
number that is unique across cameras and kinds (proposals refer to it), kept in ``survey_map_ids``. Maps an older Osprey
kept in the ``survey_maps`` table are moved into the store the first time this opens.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Final

from ..third_party.raptor_vision.mapstore import MapStore
from .store import Store

_SCHEMA = """
CREATE TABLE IF NOT EXISTS survey_runs(id INTEGER PRIMARY KEY, camera TEXT, ts REAL, kind TEXT, status TEXT,
  trigger TEXT, updated REAL, body TEXT);
CREATE TABLE IF NOT EXISTS survey_cells(run_id INTEGER, idx INTEGER, kind TEXT, ts REAL, frame TEXT, body TEXT,
  PRIMARY KEY(run_id, idx));
CREATE TABLE IF NOT EXISTS survey_map_ids(id INTEGER PRIMARY KEY, camera TEXT, kind TEXT, ms_id INTEGER);
CREATE INDEX IF NOT EXISTS survey_map_ids_at ON survey_map_ids(camera, kind, ms_id);
CREATE TABLE IF NOT EXISTS survey_proposals(id INTEGER PRIMARY KEY, map_id INTEGER, camera TEXT, type TEXT,
  status TEXT, ts REAL, body TEXT);
CREATE INDEX IF NOT EXISTS survey_proposals_status ON survey_proposals(status, camera);
CREATE TABLE IF NOT EXISTS survey_heat(camera TEXT, bx INTEGER, by INTEGER, weight REAL, updated REAL,
  PRIMARY KEY(camera, bx, by));
CREATE TABLE IF NOT EXISTS survey_pos(ts REAL, camera TEXT, pan REAL, tilt REAL, zoom REAL);
CREATE INDEX IF NOT EXISTS survey_pos_ts ON survey_pos(camera, ts);
"""
OPEN_STATUSES: Final = ("queued", "running", "paused", "analysing")
POS_KEEP_DAYS: Final = 30
POS_HEARTBEAT_SEC: Final = 30 * 60
MAP_FILES: Final = ("panorama.jpg", "labels.png", "overlay.png")


class SurveyStore:
    def __init__(self, store: Store, keep_maps: int = 4) -> None:
        self.s = store
        with store._lock:
            store._db.executescript(_SCHEMA)
        self.root = store.dir / "survey"
        self.root.mkdir(exist_ok=True, mode=0o700)
        self.maps_store = MapStore(store.dir / "survey-maps", keep=keep_maps, clock=store.clock)
        self._migrate_maps()

    def _migrate_maps(self) -> None:
        """Move the maps of the old ``survey_maps`` table (and their files in the run folders) into the map store, keeping ids."""
        if self.s._fetchone("SELECT name FROM sqlite_master WHERE type='table' AND name='survey_maps'") is None:
            return
        for row in self.s._fetchall("SELECT * FROM survey_maps ORDER BY id"):
            run_dir = self.root / str(row["run_id"])
            files = {n: (run_dir / n).read_bytes() for n in MAP_FILES if (run_dir / n).is_file()}
            body = {"ts": row["ts"], "run": row["run_id"], **json.loads(row["body"])}
            rec = self.maps_store.put(row["camera"], row["kind"], body, files)
            self.s._execute("INSERT OR REPLACE INTO survey_map_ids VALUES(?,?,?,?)", (row["id"], row["camera"], row["kind"], rec["id"]))
            for n in files:
                (run_dir / n).unlink(missing_ok=True)
        self.s._execute("DROP TABLE survey_maps")

    # ---------------------------------------------------------------- runs
    def add_run(self, camera: str, kind: str, trigger: str, body: dict[str, Any]) -> int:
        now = self.s.clock()
        _, run_id = self.s._execute("INSERT INTO survey_runs(camera,ts,kind,status,trigger,updated,body) VALUES(?,?,?,?,?,?,?)",
                                    (camera, now, kind, "queued", trigger, now, json.dumps(body)))
        self.run_dir(run_id)
        return run_id

    def run_dir(self, run_id: int) -> Path:
        path = self.root / str(int(run_id))
        path.mkdir(exist_ok=True, mode=0o700)
        return path

    def update_run(self, run_id: int, status: str | None = None, **body: Any) -> None:
        with self.s._lock:
            row = self.s._db.execute("SELECT body FROM survey_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return
            merged = {**json.loads(row["body"]), **body}
            if status is not None:
                self.s._db.execute("UPDATE survey_runs SET status=?, updated=?, body=? WHERE id=?",
                                   (status, self.s.clock(), json.dumps(merged), run_id))
            else:
                self.s._db.execute("UPDATE survey_runs SET updated=?, body=? WHERE id=?",
                                   (self.s.clock(), json.dumps(merged), run_id))

    @staticmethod
    def _run_row(row: Any) -> dict[str, Any]:
        return {"id": row["id"], "camera": row["camera"], "ts": row["ts"], "kind": row["kind"],
                "status": row["status"], "trigger": row["trigger"], "updated": row["updated"], **json.loads(row["body"])}

    def run(self, run_id: int) -> dict[str, Any] | None:
        row = self.s._fetchone("SELECT * FROM survey_runs WHERE id=?", (run_id,))
        return self._run_row(row) if row else None

    def runs(self, camera: str | None = None, statuses: tuple[str, ...] | None = None, limit: int = 20) -> list[dict[str, Any]]:
        where, args = ["1=1"], []
        if camera:
            where.append("camera=?")
            args.append(camera)
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += list(statuses)
        rows = self.s._fetchall(f"SELECT * FROM survey_runs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",  # noqa: S608
                                (*args, limit))
        return [self._run_row(r) for r in rows]

    def runs_since(self, camera: str, seconds: float) -> int:
        row = self.s._fetchone("SELECT COUNT(*) AS c FROM survey_runs WHERE camera=? AND ts>? AND trigger!='resume'",
                               (camera, self.s.clock() - seconds))
        return int(row["c"]) if row else 0

    # --------------------------------------------------------------- cells
    def save_cell(self, run_id: int, idx: int, kind: str, jpeg: bytes | None, body: dict[str, Any]) -> None:
        name = None
        if jpeg:
            name = f"cells/{idx:03d}.jpg"
            path = self.run_dir(run_id) / name
            path.parent.mkdir(exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(jpeg)
        self.s._execute("INSERT OR REPLACE INTO survey_cells VALUES(?,?,?,?,?,?)",
                        (run_id, idx, kind, self.s.clock(), name, json.dumps(body)))

    def cells(self, run_id: int) -> list[dict[str, Any]]:
        rows = self.s._fetchall("SELECT * FROM survey_cells WHERE run_id=? ORDER BY idx", (run_id,))
        return [{"idx": r["idx"], "kind": r["kind"], "ts": r["ts"], "frame": r["frame"], **json.loads(r["body"])} for r in rows]

    def cell_jpeg(self, run_id: int, name: str | None) -> bytes | None:
        if not name:
            return None
        try:
            return (self.run_dir(run_id) / name).read_bytes()
        except OSError:
            return None

    # ---------------------------------------------------------------- maps
    def write_file(self, run_id: int, name: str, data: bytes) -> None:
        path = self.run_dir(run_id) / name
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)

    def read_file(self, run_id: int, name: str) -> bytes | None:
        try:
            return (self.run_dir(run_id) / name).read_bytes()
        except OSError:
            return None

    def add_map(self, run_id: int, camera: str, kind: str, body: dict[str, Any]) -> int:
        """Store a map with the pictures the run wrote (they move out of the run folder). Returns its id."""
        run_dir = self.run_dir(run_id)
        files = {n: (run_dir / n).read_bytes() for n in MAP_FILES if (run_dir / n).is_file()}
        rec = self.maps_store.put(camera, kind, {"run": run_id, **body}, files)
        for n in files:
            (run_dir / n).unlink(missing_ok=True)
        _, lastrowid = self.s._execute("INSERT INTO survey_map_ids(camera,kind,ms_id) VALUES(?,?,?)", (camera, kind, rec["id"]))
        return lastrowid

    def _gid(self, camera: str, kind: str, ms_id: int) -> int | None:
        row = self.s._fetchone("SELECT id FROM survey_map_ids WHERE camera=? AND kind=? AND ms_id=?", (camera, kind, ms_id))
        return int(row["id"]) if row else None

    def _with_id(self, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        """A map record with Osprey's map id in ``id`` and the store's own in ``ms``."""
        if rec is None:
            return None
        gid = self._gid(rec["camera"], rec["kind"], int(rec["id"]))
        return None if gid is None else {**rec, "id": gid, "ms": rec["id"]}

    def map(self, map_id: int) -> dict[str, Any] | None:
        row = self.s._fetchone("SELECT * FROM survey_map_ids WHERE id=?", (map_id,))
        return self._with_id(self.maps_store.get(row["camera"], row["kind"], row["ms_id"])) if row else None

    def latest_map(self, camera: str, kind: str) -> dict[str, Any] | None:
        return self._with_id(self.maps_store.latest(camera, kind))

    def maps(self, camera: str, limit: int = 12) -> list[dict[str, Any]]:
        out = (self._with_id(r) for r in self.maps_store.list(camera))
        return [m for m in out if m is not None][:limit]

    def map_file(self, smap: dict[str, Any], name: str) -> bytes | None:
        return self.maps_store.read_file({"camera": smap["camera"], "kind": smap["kind"], "id": smap["ms"]}, name)

    # ----------------------------------------------------------- proposals
    def add_proposal(self, map_id: int, camera: str, kind: str, body: dict[str, Any], status: str = "pending") -> int:
        _, lastrowid = self.s._execute("INSERT INTO survey_proposals(map_id,camera,type,status,ts,body) VALUES(?,?,?,?,?,?)",
                                       (map_id, camera, kind, status, self.s.clock(), json.dumps(body)))
        return lastrowid

    @staticmethod
    def _prop(row: Any) -> dict[str, Any]:
        return {"id": row["id"], "map": row["map_id"], "camera": row["camera"], "type": row["type"],
                "status": row["status"], "ts": row["ts"], **json.loads(row["body"])}

    def proposal(self, pid: int) -> dict[str, Any] | None:
        row = self.s._fetchone("SELECT * FROM survey_proposals WHERE id=?", (pid,))
        return self._prop(row) if row else None

    def proposals(self, *, map_id: int | None = None, camera: str | None = None,
                  statuses: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        where, args = ["1=1"], []
        for col, value in (("map_id", map_id), ("camera", camera)):
            if value is not None:
                where.append(f"{col}=?")
                args.append(value)
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += list(statuses)
        rows = self.s._fetchall(f"SELECT * FROM survey_proposals WHERE {' AND '.join(where)} ORDER BY id",  # noqa: S608
                                tuple(args))
        return [self._prop(r) for r in rows]

    def update_proposal(self, pid: int, status: str | None = None, **body: Any) -> None:
        with self.s._lock:
            row = self.s._db.execute("SELECT body FROM survey_proposals WHERE id=?", (pid,)).fetchone()
            if row is None:
                return
            merged = json.dumps({**json.loads(row["body"]), **body})
            if status is None:
                self.s._db.execute("UPDATE survey_proposals SET body=? WHERE id=?", (merged, pid))
            else:
                self.s._db.execute("UPDATE survey_proposals SET status=?, body=? WHERE id=?", (status, merged, pid))

    def count_pending(self, camera: str | None = None) -> int:
        if camera:
            row = self.s._fetchone("SELECT COUNT(*) AS c FROM survey_proposals WHERE status='pending' AND camera=? "
                                   "AND type!='frigate'", (camera,))
        else:
            row = self.s._fetchone("SELECT COUNT(*) AS c FROM survey_proposals WHERE status='pending' "
                                   "AND type!='frigate'")
        return int(row["c"]) if row else 0

    # ---------------------------------------------------------------- heat
    def add_heat(self, camera: str, bx: int, by: int, amount: float, half_life_days: float) -> None:
        now = self.s.clock()
        half_life_sec = max(half_life_days, 1e-6) * 86400
        with self.s._lock:
            row = self.s._db.execute("SELECT weight, updated FROM survey_heat WHERE camera=? AND bx=? AND by=?",
                                     (camera, bx, by)).fetchone()
            old = float(row["weight"]) * 0.5 ** (max(0.0, now - float(row["updated"])) / half_life_sec) if row else 0.0
            self.s._db.execute("INSERT OR REPLACE INTO survey_heat VALUES(?,?,?,?,?)", (camera, bx, by, old + amount, now))

    def heat(self, camera: str, half_life_days: float, *, scaled: bool = True) -> dict[tuple[int, int], float]:
        """Decayed weights per block, scaled so the busiest block is 1 (``scaled=False``: the decayed event counts)."""
        now = self.s.clock()
        half_life_sec = max(half_life_days, 1e-6) * 86400
        rows = self.s._fetchall("SELECT bx, by, weight, updated FROM survey_heat WHERE camera=?", (camera,))
        raw = {(r["bx"], r["by"]): float(r["weight"]) * 0.5 ** (max(0.0, now - float(r["updated"])) / half_life_sec)
               for r in rows}
        if not scaled:
            return {k: v for k, v in raw.items() if v > 0.001}
        top = max(raw.values(), default=0.0)
        return {k: v / top for k, v in raw.items() if top > 0 and v / top > 0.001}

    # ------------------------------------------------------------ position
    def log_position(self, camera: str, pan: float, tilt: float, zoom: float,
                     heartbeat_sec: float = POS_HEARTBEAT_SEC) -> None:
        now = self.s.clock()
        with self.s._lock:
            last = self.s._db.execute("SELECT ts, pan, tilt, zoom FROM survey_pos WHERE camera=? ORDER BY ts DESC LIMIT 1",
                                      (camera,)).fetchone()
            if (last and now - float(last["ts"]) < heartbeat_sec
                    and abs(last["pan"] - pan) < 1e-3
                    and abs(last["tilt"] - tilt) < 1e-3
                    and abs(last["zoom"] - zoom) < 1e-3):
                return
            self.s._db.execute("INSERT INTO survey_pos VALUES(?,?,?,?,?)", (now, camera, pan, tilt, zoom))

    def position_at(self, camera: str, ts: float, within: float = 6 * 3600) -> tuple[float, float, float] | None:
        """Where the camera was at ``ts``: the last logged position at or before it, if not too old."""
        row = self.s._fetchone("SELECT ts, pan, tilt, zoom FROM survey_pos WHERE camera=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                               (camera, ts))
        return (row["pan"], row["tilt"], row["zoom"]) if row is not None and ts - row["ts"] <= within else None

    # ----------------------------------------------------------- retention
    def cleanup(self, *, frames_days: float) -> int:
        """Drop the raw captures of runs that no longer have a map, and old captures of those that do.

        The maps themselves are pruned by the map store as new ones arrive (``keep_maps`` per camera and kind); ids of
        pruned maps are forgotten here.
        """
        now = self.s.clock()
        removed = 0
        keep_runs: set[int] = set()
        for row in self.s._fetchall("SELECT id, camera, kind, ms_id FROM survey_map_ids"):
            rec = self.maps_store.get(row["camera"], row["kind"], row["ms_id"])
            if rec is None:
                self.s._execute("DELETE FROM survey_map_ids WHERE id=?", (row["id"],))
            else:
                keep_runs.add(int(rec["run"]))
        for open_run in self.runs(statuses=(*OPEN_STATUSES, "interrupted"), limit=50):
            keep_runs.add(open_run["id"])
        for path in self.root.iterdir():
            if not path.is_dir() or not path.name.isdigit():
                continue
            run_id = int(path.name)
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if run_id not in keep_runs and now - mtime > 3600:
                shutil.rmtree(path, ignore_errors=True)
                self.s._execute("DELETE FROM survey_cells WHERE run_id=?", (run_id,))
                removed += 1
            elif run_id in keep_runs and now - mtime > frames_days * 86400:
                cells = path / "cells"
                if cells.is_dir():
                    shutil.rmtree(cells, ignore_errors=True)
                    removed += 1
        self.s._execute("DELETE FROM survey_pos WHERE ts<?", (now - POS_KEEP_DAYS * 86400,))
        self.s._execute("DELETE FROM survey_proposals WHERE ts<? AND status IN ('rejected','expired','reverted','failed')",
                        (now - 90 * 86400,))
        return removed

    def purge(self) -> None:
        with self.s._lock:
            for table in ("survey_runs", "survey_cells", "survey_map_ids", "survey_proposals", "survey_heat", "survey_pos"):
                self.s._db.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed names
        shutil.rmtree(self.root, ignore_errors=True)
        self.root.mkdir(exist_ok=True, mode=0o700)
        if self.maps_store.root.exists():
            for entry in self.maps_store.root.iterdir():
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
