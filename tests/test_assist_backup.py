"""Assist's export and restore: all or nothing."""

from __future__ import annotations

from pathlib import Path

import pytest

from osprey.assist import backup
from osprey.assist.store import Store
from osprey.assist.survey_store import SurveyStore


def _store(path: Path) -> Store:
    store = Store(path)
    SurveyStore(store)
    return store


def test_round_trip_keeps_settings_learning_and_heat(tmp_path: Path) -> None:
    a = _store(tmp_path / "a")
    a.put("mode:quality", "suggest")
    a.set_profile("cam", "gate", "DAY", {"gain": 40.0})
    a._execute("INSERT INTO survey_heat VALUES('cam',1,2,0.5,1.0)")
    doc = backup.export(a)
    b = _store(tmp_path / "b")
    b.put("mode:quality", "off")
    assert backup.restore(b, doc)["kv"] == 1
    assert b.get("mode:quality") == "suggest"
    assert b.profile("cam", "gate", "DAY") == {"gain": 40.0}
    row = b._fetchone("SELECT weight FROM survey_heat")
    assert row is not None and row[0] == 0.5


def test_a_bad_row_changes_nothing(tmp_path: Path) -> None:
    s = _store(tmp_path / "s")
    s.put("enabled", True)
    doc = backup.export(s)
    doc["tables"]["profiles"] = {"columns": ["camera", "preset", "scene", "body"], "rows": [["x", "y"]]}
    with pytest.raises(backup.BackupError):
        backup.restore(s, doc)
    assert s.get("enabled") is True


def test_a_failure_inside_the_write_rolls_back(tmp_path: Path) -> None:
    s = _store(tmp_path / "s")
    s.put("enabled", True)
    doc = backup.export(s)
    # Two rows with the same key pass the shape check and fail on the primary key, mid-transaction.
    doc["tables"]["kv"]["rows"] = [["a", "1"], ["a", "2"]]
    with pytest.raises(Exception):  # noqa: B017 - sqlite3.IntegrityError
        backup.restore(s, doc)
    assert s.get("enabled") is True


def test_other_tables_and_versions_are_refused(tmp_path: Path) -> None:
    s = _store(tmp_path / "s")
    with pytest.raises(backup.BackupError):
        backup.restore(s, {"tables": {"decisions": {"columns": [], "rows": []}}})
    with pytest.raises(backup.BackupError):
        backup.restore(s, {"tables": {"kv": {"columns": ["key"], "rows": []}}})
    with pytest.raises(backup.BackupError):
        backup.restore(s, None)
