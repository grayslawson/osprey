"""Assist's own state: SQLite for the log and the learning, JPEG files for the frames.

Nothing here lives in Osprey's state directory and the controller never reads it. The
directory is 0700 and the files are 0600. Learning is plain counting and moving
averages in these tables, so a decision can be replayed from them.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS samples(id INTEGER PRIMARY KEY, ts REAL, camera TEXT, preset TEXT, scene TEXT,
  hour INTEGER, source TEXT, metrics TEXT, frame TEXT);
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS baselines(camera TEXT, preset TEXT, scene TEXT, hour INTEGER, metric TEXT,
  n INTEGER, mean REAL, var REAL, updated REAL, PRIMARY KEY(camera, preset, scene, hour, metric));
CREATE TABLE IF NOT EXISTS decisions(id INTEGER PRIMARY KEY, ts REAL, camera TEXT, capability TEXT, preset TEXT,
  scene TEXT, trigger TEXT, problem TEXT, confidence REAL, source TEXT, status TEXT, structural INTEGER,
  expires_at REAL, resolved_at REAL, before_frame TEXT, after_frame TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS decisions_status ON decisions(status, ts);
CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY, decision_id INTEGER, ts REAL, principal TEXT,
  verdict TEXT, reason TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS levers(camera TEXT, preset TEXT, scene TEXT, problem TEXT, lever TEXT,
  good INTEGER DEFAULT 0, bad INTEGER DEFAULT 0, cooldown_until REAL DEFAULT 0, last_dir INTEGER DEFAULT 0,
  flips TEXT DEFAULT '[]', frozen INTEGER DEFAULT 0, PRIMARY KEY(camera, preset, scene, problem, lever));
CREATE TABLE IF NOT EXISTS profiles(camera TEXT, preset TEXT, scene TEXT, body TEXT,
  PRIMARY KEY(camera, preset, scene));
CREATE TABLE IF NOT EXISTS ledger(ts REAL, camera TEXT, kind TEXT);
CREATE INDEX IF NOT EXISTS ledger_ts ON ledger(ts);
CREATE TABLE IF NOT EXISTS model_calls(ts REAL, provider TEXT, model TEXT, task TEXT, ms REAL, tokens_in INTEGER,
  tokens_out INTEGER, cost REAL, ok INTEGER, error TEXT);
CREATE TABLE IF NOT EXISTS exemplars(id INTEGER PRIMARY KEY, decision_id INTEGER UNIQUE, ts REAL, camera TEXT, preset TEXT,
  scene TEXT, problem TEXT, verdict TEXT, reason TEXT, change TEXT, features TEXT, frame TEXT, pinned INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS activity(ts REAL, camera TEXT, event_id TEXT, label TEXT, score REAL, point TEXT, scene TEXT,
  weight REAL);
CREATE INDEX IF NOT EXISTS activity_ts ON activity(camera, ts);
CREATE TABLE IF NOT EXISTS people_xy(camera TEXT, preset TEXT, ts REAL, event_id TEXT, cx REAL, cy REAL);
CREATE INDEX IF NOT EXISTS people_xy_at ON people_xy(camera, preset, ts);
CREATE TABLE IF NOT EXISTS visits(camera TEXT, point TEXT, scene TEXT, start REAL, end REAL);
CREATE INDEX IF NOT EXISTS visits_start ON visits(camera, start);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
_NAME = re.compile(r"^[0-9]{8}[a-z]?_[0-9a-f]{8}$")


class Store:
    def __init__(self, directory: str | os.PathLike[str], clock: Callable[[], float] = time.time) -> None:
        self.dir = Path(directory)
        self.clock = clock
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.dir, 0o700)
        self.frames_dir = self.dir / "frames"
        self.frames_dir.mkdir(exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        path = self.dir / "assist.db"
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript(_SCHEMA)
            self._db.execute("DELETE FROM kv WHERE value IS NULL")
        for suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(str(path) + suffix, 0o600)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _fetchone(self, sql: str, args: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._db.execute(sql, args).fetchone()
            return row

    def _fetchall(self, sql: str, args: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _execute(self, sql: str, args: tuple[Any, ...] = ()) -> tuple[int, int]:
        with self._lock:
            cur = self._db.execute(sql, args)
            return int(cur.rowcount), int(cur.lastrowid or 0)

    # ------------------------------------------------------------------ kv
    def get(self, key: str, default: Any = None) -> Any:
        row = self._fetchone("SELECT value FROM kv WHERE key=?", (key,))
        if row is None or row["value"] is None:
            return default
        try:
            return json.loads(row["value"])
        except (ValueError, TypeError):
            return default

    def put(self, key: str, value: Any) -> None:
        self._execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?, ?)", (key, json.dumps(value)))

    # -------------------------------------------------------------- frames
    def save_frame(self, jpeg: bytes, kind: str = "q") -> str:
        """Write a JPEG and return its name. ``kind`` is ``q`` (quality) or ``f`` (follow-up, people)."""
        now = time.gmtime(self.clock())
        name = f"{time.strftime('%Y%m%d', now)}{kind if kind != 'q' else ''}_{secrets.token_hex(4)}"
        folder = self.frames_dir / time.strftime("%Y-%m-%d", now)
        folder.mkdir(exist_ok=True, mode=0o700)
        path = folder / f"{name}.jpg"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(jpeg)
        return name

    def frame(self, name: str) -> bytes | None:
        path = self.frame_path(name)
        try:
            return path.read_bytes() if path is not None else None
        except OSError:
            return None

    def frame_path(self, name: str) -> Path | None:
        if not _NAME.fullmatch(name):
            return None
        stamp = name[:8]
        return self.frames_dir / f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}" / f"{name}.jpg"

    # ------------------------------------------------------------- samples
    def add_sample(self, camera: str, preset: str, scene: str, source: str, metrics: dict[str, Any],
                   frame: str | None = None) -> int:
        now = self.clock()
        hour = time.localtime(now).tm_hour
        _, lastrowid = self._execute("INSERT INTO samples(ts,camera,preset,scene,hour,source,metrics,frame) VALUES(?,?,?,?,?,?,?,?)",
                                     (now, camera, preset, scene, hour, source, json.dumps(metrics), frame))
        return lastrowid

    def samples_since(self, camera: str, preset: str, scene: str, since: float) -> list[tuple[float, dict[str, Any]]]:
        rows = self._fetchall("SELECT ts, metrics FROM samples WHERE camera=? AND preset=? AND scene=? AND ts>? ORDER BY ts",
                              (camera, preset, scene, since))
        return [(r["ts"], json.loads(r["metrics"])) for r in rows]

    # ----------------------------------------------------------- baselines
    def baseline(self, camera: str, preset: str, scene: str, hour: int, metric: str) -> tuple[int, float, float] | None:
        row = self._fetchone("SELECT n,mean,var FROM baselines WHERE camera=? AND preset=? AND scene=? AND hour=? AND metric=?",
                             (camera, preset, scene, hour, metric))
        return (int(row["n"]), float(row["mean"]), float(row["var"])) if row else None

    def set_baseline(self, camera: str, preset: str, scene: str, hour: int, metric: str,
                     n: int, mean: float, var: float) -> None:
        self._execute("INSERT OR REPLACE INTO baselines VALUES(?,?,?,?,?,?,?,?,?)",
                      (camera, preset, scene, hour, metric, n, mean, var, self.clock()))

    # ----------------------------------------------------------- decisions
    def add_decision(self, row: dict[str, Any], body: dict[str, Any]) -> int:
        _, lastrowid = self._execute(
            "INSERT INTO decisions(ts,camera,capability,preset,scene,trigger,problem,confidence,source,status,"
            "structural,expires_at,before_frame,after_frame,body) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.clock(), row["camera"], row.get("capability", "quality"), row["preset"], row["scene"], row["trigger"],
             row["problem"], row["confidence"], row["source"], row["status"], int(bool(row.get("structural"))),
             row.get("expires_at"), row.get("before_frame"), row.get("after_frame"), json.dumps(body)))
        return lastrowid

    def update_decision(self, decision_id: int, **fields: Any) -> None:
        body_patch = fields.pop("body", None)
        with self._lock:
            if body_patch:
                row = self._db.execute("SELECT body FROM decisions WHERE id=?", (decision_id,)).fetchone()
                if row is not None:
                    merged = {**json.loads(row["body"]), **body_patch}
                    fields["body"] = json.dumps(merged)
            if "structural" in fields:
                fields["structural"] = int(bool(fields["structural"]))
            if not fields:
                return
            names = ", ".join(f"{k}=?" for k in fields)
            self._db.execute(f"UPDATE decisions SET {names} WHERE id=?", (*fields.values(), decision_id))  # noqa: S608

    def decision(self, decision_id: int) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM decisions WHERE id=?", (decision_id,))
        return self._decision(row) if row else None

    def decisions(self, *, statuses: tuple[str, ...] | None = None, camera: str | None = None,
                  limit: int = 50, before: int | None = None) -> list[dict[str, Any]]:
        where: list[str] = ["1=1"]
        args: list[Any] = []
        if statuses:
            where.append(f"status IN ({','.join('?' * len(statuses))})")
            args += list(statuses)
        if camera:
            where.append("camera=?")
            args.append(camera)
        if before:
            where.append("id<?")
            args.append(before)
        rows = self._fetchall(f"SELECT * FROM decisions WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",  # noqa: S608
                              (*args, max(1, min(limit, 500))))
        return [self._decision(r) for r in rows]

    def count_decisions(self, status: str) -> int:
        row = self._fetchone("SELECT COUNT(*) AS c FROM decisions WHERE status=?", (status,))
        return int(row["c"]) if row else 0

    @staticmethod
    def _decision(row: sqlite3.Row) -> dict[str, Any]:
        out = {k: row[k] for k in row.keys() if k != "body"}  # noqa: SIM118 - sqlite3.Row
        out["structural"] = bool(out["structural"])
        out.update(json.loads(row["body"]))
        return out

    # ------------------------------------------------------------ feedback
    def add_feedback(self, decision_id: int, principal: str, verdict: str, reason: str = "", note: str = "") -> None:
        self._execute("INSERT INTO feedback(decision_id,ts,principal,verdict,reason,note) VALUES(?,?,?,?,?,?)",
                      (decision_id, self.clock(), principal, verdict, reason, note[:500]))

    def feedback_for(self, camera: str, preset: str, problem: str, limit: int = 3) -> list[dict[str, Any]]:
        rows = self._fetchall(
            "SELECT f.verdict, f.reason, d.scene, d.body FROM feedback f JOIN decisions d ON d.id=f.decision_id "
            "WHERE d.camera=? AND d.preset=? AND d.problem=? ORDER BY f.id DESC LIMIT ?",
            (camera, preset, problem, limit))
        return [{"verdict": r["verdict"], "reason": r["reason"], "scene": r["scene"],
                 "change": json.loads(r["body"]).get("change", "")} for r in rows]

    # ----------------------------------------------------------- exemplars
    def add_exemplar(self, decision_id: int, row: dict[str, Any], verdict: str, reason: str, limit: int) -> None:
        """Remember an approved or rejected decision as a few-shot example. Beyond ``limit`` per camera the oldest unpinned goes."""
        if limit <= 0:
            return
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO exemplars(decision_id,ts,camera,preset,scene,problem,verdict,reason,change,features,frame,pinned) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,COALESCE((SELECT pinned FROM exemplars WHERE decision_id=?),0))",
                (decision_id, self.clock(), row["camera"], row["preset"], row["scene"], row["problem"], verdict, reason,
                 row.get("change") or "", json.dumps(row.get("metrics") or {}), row.get("before_frame"), decision_id))
            self._db.execute(
                "DELETE FROM exemplars WHERE pinned=0 AND camera=? AND id NOT IN "
                "(SELECT id FROM exemplars WHERE camera=? ORDER BY pinned DESC, id DESC LIMIT ?)",
                (row["camera"], row["camera"], limit))

    def exemplars(self, camera: str) -> list[dict[str, Any]]:
        rows = self._fetchall("SELECT * FROM exemplars WHERE camera=? ORDER BY pinned DESC, id DESC", (camera,))
        return [{**{k: r[k] for k in r.keys()}, "features": json.loads(r["features"]), "pinned": bool(r["pinned"])} for r in rows]  # noqa: SIM118

    def pin_exemplar(self, exemplar_id: int, pinned: bool, limit: int) -> bool:
        """Pin keeps the example and its picture for good. At most ``limit`` per camera. False when it does not exist or is full."""
        with self._lock:
            row = self._db.execute("SELECT camera FROM exemplars WHERE id=?", (exemplar_id,)).fetchone()
            if row is None:
                return False
            if pinned and self._db.execute(
                "SELECT COUNT(*) AS c FROM exemplars WHERE camera=? AND pinned=1", (row["camera"],)
            ).fetchone()["c"] >= limit:
                return False
            self._db.execute("UPDATE exemplars SET pinned=? WHERE id=?", (int(pinned), exemplar_id))
            return True

    def exemplars_near(self, camera: str, preset: str, features: dict[str, Any], k: int = 3) -> list[dict[str, Any]]:
        """The k closest remembered decisions by picture measurements, the same preset first."""
        def distance(other: dict[str, Any]) -> float:
            keys = [key for key in features if isinstance(features[key], (int, float)) and not isinstance(features[key], bool)
                    and key in other and isinstance(other[key], (int, float)) and not isinstance(other[key], bool)]
            if not keys:
                return 1.0
            return float(sum(abs(features[key] - other[key]) / (abs(features[key]) + abs(other[key]) + 1e-6) for key in keys) / len(keys))
        return sorted(self.exemplars(camera), key=lambda e: (e["preset"] != preset, distance(e["features"])))[:k]

    def last_feedback(self, decision_id: int) -> dict[str, Any] | None:
        """The newest person's answer on one decision, ignoring the engine's own 'apply' marks."""
        row = self._fetchone("SELECT verdict, reason FROM feedback WHERE decision_id=? AND verdict!='apply' "
                             "ORDER BY id DESC LIMIT 1", (decision_id,))
        return {"verdict": row["verdict"], "reason": row["reason"]} if row else None

    def reject_count(self, camera: str, preset: str, problem: str) -> int:
        row = self._fetchone(
            "SELECT COUNT(*) AS c FROM feedback f JOIN decisions d ON d.id=f.decision_id WHERE d.camera=? "
            "AND d.preset=? AND d.problem=? AND f.verdict='reject' AND f.reason='not_a_problem'",
            (camera, preset, problem))
        return int(row["c"]) if row else 0

    # -------------------------------------------------------------- levers
    def lever(self, camera: str, preset: str, scene: str, problem: str, lever: str) -> dict[str, Any]:
        row = self._fetchone("SELECT * FROM levers WHERE camera=? AND preset=? AND scene=? AND problem=? AND lever=?",
                             (camera, preset, scene, problem, lever))
        if row is None:
            return {"good": 0, "bad": 0, "cooldown_until": 0.0, "last_dir": 0, "flips": [], "frozen": False}
        out = {k: row[k] for k in row.keys()}  # noqa: SIM118
        out["flips"] = json.loads(out["flips"])
        out["frozen"] = bool(out["frozen"])
        return out

    def save_lever(self, camera: str, preset: str, scene: str, problem: str, lever: str, state: dict[str, Any]) -> None:
        self._execute("INSERT OR REPLACE INTO levers VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (camera, preset, scene, problem, lever, state["good"], state["bad"], state["cooldown_until"],
                       state["last_dir"], json.dumps(state["flips"]), int(state["frozen"])))

    def blocked_levers(self, camera: str, preset: str, scene: str, problem: str) -> frozenset[str]:
        now = self.clock()
        rows = self._fetchall("SELECT lever FROM levers WHERE camera=? AND preset=? AND scene=? AND problem=? "
                              "AND (cooldown_until>? OR frozen=1)", (camera, preset, scene, problem, now))
        return frozenset(r["lever"] for r in rows)

    # ------------------------------------------------------------ profiles
    def profile(self, camera: str, preset: str, scene: str) -> dict[str, float]:
        row = self._fetchone("SELECT body FROM profiles WHERE camera=? AND preset=? AND scene=?",
                             (camera, preset, scene))
        return dict(json.loads(row["body"])) if row else {}

    def set_profile(self, camera: str, preset: str, scene: str, body: dict[str, float]) -> None:
        self._execute("INSERT OR REPLACE INTO profiles VALUES(?,?,?,?)", (camera, preset, scene, json.dumps(body)))

    def profile_keys(self, camera: str) -> set[str]:
        keys: set[str] = set()
        for row in self._fetchall("SELECT body FROM profiles WHERE camera=?", (camera,)):
            keys |= set(json.loads(row["body"]))
        return keys

    # -------------------------------------------------------------- ledger
    def spend(self, camera: str, kind: str) -> None:
        self._execute("INSERT INTO ledger VALUES(?,?,?)", (self.clock(), camera, kind))

    def spent(self, camera: str, kind: str, window_sec: float) -> int:
        row = self._fetchone("SELECT COUNT(*) AS c FROM ledger WHERE camera=? AND kind=? AND ts>?",
                             (camera, kind, self.clock() - window_sec))
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------ patrol data
    def add_activity(self, camera: str, ts: float, event_id: str, label: str, score: float, point: str, scene: str,
                     weight: float) -> None:
        self._execute("INSERT INTO activity VALUES(?,?,?,?,?,?,?,?)", (ts, camera, event_id, label, score, point, scene, weight))

    def activity(self, camera: str, since: float) -> list[dict[str, Any]]:
        return [dict(r) for r in self._fetchall("SELECT * FROM activity WHERE camera=? AND ts>=? ORDER BY ts", (camera, since))]

    def add_people_xy(self, camera: str, preset: str, ts: float, event_id: str, cx: float, cy: float) -> None:
        """Where in the picture (0..1) Frigate saw a person while the camera stood at ``preset``."""
        self._execute("INSERT INTO people_xy VALUES(?,?,?,?,?,?)", (camera, preset, ts, event_id, cx, cy))

    def people_xy(self, camera: str, preset: str, since: float) -> list[tuple[float, float, float]]:
        rows = self._fetchall("SELECT ts, cx, cy FROM people_xy WHERE camera=? AND preset=? AND ts>=? ORDER BY ts", (camera, preset, since))
        return [(r["ts"], r["cx"], r["cy"]) for r in rows]

    def add_visit(self, camera: str, point: str, scene: str, start: float, end: float) -> None:
        self._execute("INSERT INTO visits VALUES(?,?,?,?,?)", (camera, point, scene, start, end))

    def visits(self, camera: str, since: float) -> list[dict[str, Any]]:
        return [dict(r) for r in self._fetchall("SELECT * FROM visits WHERE camera=? AND start>=? ORDER BY start", (camera, since))]

    # --------------------------------------------------------- model calls
    def log_call(self, rec: dict[str, Any]) -> None:
        self._execute("INSERT INTO model_calls VALUES(?,?,?,?,?,?,?,?,?,?)",
                      (self.clock(), rec.get("provider"), rec.get("model"), rec.get("task"), rec.get("ms"),
                       rec.get("tokens_in"), rec.get("tokens_out"), rec.get("cost"), int(bool(rec.get("ok"))), rec.get("error")))

    def calls_today(self) -> int:
        row = self._fetchone("SELECT COUNT(*) AS c FROM model_calls WHERE ts>?", (self.clock() - 86400,))
        return int(row["c"]) if row else 0

    # ------------------------------------------------------------ insights
    def insights(self, camera: str, days: float = 7.0, points: int = 40) -> dict[str, Any]:
        """Per-preset sharpness and glare trends, each preset's share of the samples, time spent at each patrol point, and model use.

        A trend is ``points`` averages over the window, oldest first, ``None`` where nothing was
        sampled. Reads at most 50,000 rows, so a long window on a busy camera is a sample, not all.
        """
        if days <= 0 or points < 1:
            raise ValueError("days and points must be positive")
        now = self.clock()
        start = now - days * 86400
        width = (now - start) / points
        rows = self._fetchall("SELECT ts, preset, metrics FROM samples WHERE camera=? AND ts>? ORDER BY ts LIMIT 50000",
                              (camera, start))
        acc: dict[str, dict[str, Any]] = {}
        for row in rows:
            m = json.loads(row["metrics"])
            slot = min(points - 1, int((row["ts"] - start) / width))
            a = acc.setdefault(row["preset"], {"n": 0, "sharp": [[0.0, 0] for _ in range(points)], "glare": [[0.0, 0] for _ in range(points)]})
            a["n"] += 1
            for key in ("sharp", "glare"):
                if isinstance(m.get(key), (int, float)):
                    a[key][slot][0] += float(m[key])
                    a[key][slot][1] += 1
        total = sum(a["n"] for a in acc.values()) or 1
        presets = [{"preset": name, "samples": a["n"], "share": a["n"] / total,
                    "sharp": [round(t / n, 4) if n else None for t, n in a["sharp"]],
                    "glare": [round(t / n, 4) if n else None for t, n in a["glare"]]}
                   for name, a in sorted(acc.items(), key=lambda kv: -kv[1]["n"])]
        dwell: dict[str, dict[str, Any]] = {}
        for v in self.visits(camera, start):   # seconds parked at each patrol point, per slot (a visit counts where it began)
            d = dwell.setdefault(v["point"], {"visits": 0, "seconds": 0.0, "series": [0.0] * points})
            d["visits"] += 1
            d["seconds"] += max(0.0, v["end"] - v["start"])
            d["series"][min(points - 1, int((v["start"] - start) / width))] += max(0.0, v["end"] - v["start"])
        patrol = [{"point": k, "visits": d["visits"], "seconds": round(d["seconds"], 1), "series": [round(x, 1) for x in d["series"]]}
                  for k, d in sorted(dwell.items(), key=lambda kv: -kv[1]["seconds"])]
        days_back = max(1, math.ceil(days))
        by_day = [{"day": time.strftime("%Y-%m-%d", time.localtime(r["d"] * 86400)), "calls": r["calls"], "cost": r["cost"] or 0.0,
                   "errors": r["errors"]}
                  for r in self._fetchall("SELECT CAST(ts/86400 AS INTEGER) AS d, COUNT(*) AS calls, SUM(cost) AS cost, "
                                          "SUM(1-ok) AS errors FROM model_calls WHERE ts>? GROUP BY d ORDER BY d",
                                          (now - days_back * 86400,))]
        by_task = [dict(r) for r in self._fetchall(
            "SELECT task, model, COUNT(*) AS calls, SUM(cost) AS cost, AVG(ms) AS ms FROM model_calls WHERE ts>? "
            "GROUP BY task, model ORDER BY calls DESC", (start,))]
        counts = {r["status"]: r["c"] for r in self._fetchall(
            "SELECT status, COUNT(*) AS c FROM decisions WHERE camera=? AND ts>? GROUP BY status", (camera, start))}
        return {"camera": camera, "days": days, "start": start, "end": now, "presets": presets, "patrol": patrol,
                "model": {"by_day": by_day, "by_task": by_task, "cost": sum(d["cost"] for d in by_day), "calls": sum(d["calls"] for d in by_day)},
                "decisions": counts}

    # ----------------------------------------------------------- retention
    def cleanup(self, *, frames_days: float, followup_days: float, samples_days: float, decisions_days: float,
                max_frames_mb: int, pending_grace_days: float = 7) -> dict[str, int]:
        """Drop what has outlived its retention. Frames of pending or recently resolved suggestions stay."""
        now = self.clock()
        keep: set[str] = {r["frame"] for r in self._fetchall("SELECT frame FROM exemplars WHERE pinned=1 AND frame IS NOT NULL")}
        cutoff = now - pending_grace_days * 86400
        for row in self._fetchall("SELECT before_frame, after_frame FROM decisions WHERE status='pending' "
                                  "OR (resolved_at IS NOT NULL AND resolved_at>?) OR (resolved_at IS NULL AND ts>?)",
                                  (cutoff, cutoff)):
            keep |= {n for n in (row["before_frame"], row["after_frame"]) if n}
        removed = 0
        entries: list[tuple[float, Path, int]] = []
        for path in self.frames_dir.glob("*/*.jpg"):
            try:
                st = path.stat()
            except OSError:
                continue
            age = now - st.st_mtime
            limit = (followup_days if re.fullmatch(r"\d{8}f_[0-9a-f]{8}", path.stem) else frames_days) * 86400
            if path.stem in keep:
                entries.append((st.st_mtime, path, st.st_size))
                continue
            if age > limit:
                path.unlink(missing_ok=True)
                removed += 1
            else:
                entries.append((st.st_mtime, path, st.st_size))
        total = sum(size for _, _, size in entries)
        for _, path, size in sorted(entries):  # oldest first, never a pending suggestion's frames
            if total <= max_frames_mb * 1024 * 1024:
                break
            if path.stem in keep:
                continue
            total -= size
            path.unlink(missing_ok=True)
            removed += 1
        for folder in self.frames_dir.iterdir():
            try:
                if folder.is_dir() and not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                continue
        samples_removed, _ = self._execute("DELETE FROM samples WHERE ts<?", (now - samples_days * 86400,))
        decisions_removed, _ = self._execute("DELETE FROM decisions WHERE ts<? AND status NOT IN ('pending','applied')",
                                             (now - decisions_days * 86400,))
        feedback_removed, _ = self._execute(
            "DELETE FROM feedback WHERE NOT EXISTS (SELECT 1 FROM decisions d WHERE d.id=feedback.decision_id)")
        self._execute("DELETE FROM model_calls WHERE ts<?", (now - decisions_days * 86400,))
        self._execute("DELETE FROM ledger WHERE ts<?", (now - 8 * 86400,))
        self._execute("DELETE FROM activity WHERE ts<?", (now - samples_days * 86400,))
        self._execute("DELETE FROM people_xy WHERE ts<?", (now - samples_days * 86400,))
        self._execute("DELETE FROM visits WHERE start<?", (now - samples_days * 86400,))
        free_row = self._fetchone("PRAGMA freelist_count")
        total_row = self._fetchone("PRAGMA page_count")
        free = free_row[0] if free_row else 0
        total_pages = total_row[0] if total_row else 0
        if total_pages and free / total_pages > 0.2:
            self._execute("VACUUM")
        return {"frames": removed, "samples": samples_removed, "decisions": decisions_removed,
                "feedback": feedback_removed}

    def purge(self) -> None:
        """Forget everything: frames, the log and the learning."""
        with self._lock:
            for table in ("samples", "baselines", "decisions", "feedback", "exemplars", "levers", "profiles", "ledger",
                          "model_calls", "activity", "people_xy", "visits"):
                self._db.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed names
            self._db.execute("VACUUM")
        shutil.rmtree(self.frames_dir, ignore_errors=True)
        self.frames_dir.mkdir(exist_ok=True, mode=0o700)
