"""Tests for scripts/bump_version.py and PEP 440 nightly ordering."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "bump_version.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bump_version", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


bv = _load()


def test_parse_version_accepts_pep440_variants() -> None:
    for raw in ["0.9.0", "v0.9.0", "0.9.0a1", "0.9.0b8", "0.9.0rc2", "0.9.0b9.dev20261230", "0.9.1.dev20261230"]:
        assert bv.parse_version(raw)
    for bad in ["0.9", "1.0.0-beta1", "nightly", "1.2.3+local"]:
        with pytest.raises(ValueError):
            bv.parse_version(bad)


def test_next_nightly_sorts_strictly_between_current_and_next_release() -> None:
    cases = [
        ("0.9.0b8", "0.9.0b9.dev20261230", "0.9.0b9"),
        ("0.9.0a2", "0.9.0a3.dev20261230", "0.9.0a3"),
        ("0.9.0rc1", "0.9.0rc2.dev20261230", "0.9.0rc2"),
        ("0.9.0", "0.9.1.dev20261230", "0.9.1"),
    ]
    for current, expected, upcoming in cases:
        computed = bv.next_nightly(current, date_str="20261230")
        assert computed == expected
        assert bv.parse_version(current).sort_key() < bv.parse_version(computed).sort_key()
        assert bv.parse_version(computed).sort_key() < bv.parse_version(upcoming).sort_key()


def test_next_nightly_replaces_existing_dev_stamp() -> None:
    assert bv.next_nightly("0.9.0b9.dev20261229", date_str="20261230") == "0.9.0b9.dev20261230"


def test_classify_commits_matches_cliff_rules() -> None:
    assert bv.classify_commits(["chore: tidy readme", "build(deps): bump ruff", "ci: speed up cache"]) == "none"
    assert bv.classify_commits(["fix(onvif): reject malformed xml"]) == "patch"
    assert bv.classify_commits(["feat(ui): add dark mode", "fix: small typo"]) == "minor"
    assert bv.classify_commits(["feat(api)!: rename endpoint"]) == "major"
    assert bv.classify_commits(["refactor: split module\n\nBREAKING CHANGE: config format"]) == "major"


def test_next_release_respects_prerelease_and_stable_channels() -> None:
    assert bv.next_release("0.9.0b8", "patch", channel="auto") == "0.9.0b9"
    assert bv.next_release("0.9.0b8", "minor", channel="auto") == "0.9.0b9"
    assert bv.next_release("0.9.0b8", "major", channel="auto") == "0.9.0b9"
    assert bv.next_release("0.9.0b8", "rc", channel="auto") == "0.9.0rc1"
    assert bv.next_release("0.9.0b8", "final", channel="auto") == "0.9.0"
    assert bv.next_release("0.9.0", "patch", channel="auto") == "0.9.1"
    assert bv.next_release("0.9.0", "minor", channel="auto") == "0.10.0"
    assert bv.next_release("0.9.0", "major", channel="auto") == "0.10.0"
    assert bv.next_release("0.9.0", "major", channel="stable") == "1.0.0"
    assert bv.next_release("1.2.3", "major", channel="auto") == "2.0.0"


def test_to_nuget_version() -> None:
    assert bv.to_nuget_version("0.9.0b8") == "0.9.0-beta8"
    assert bv.to_nuget_version("0.9.0b9.dev20261230") == "0.9.0-beta9-dev20261230"
    assert bv.to_nuget_version("0.9.1.dev20261230") == "0.9.1-dev.20261230"
    assert bv.to_nuget_version("1.0.0") == "1.0.0"


def test_apply_version_updates_all_manifests_and_prose(tmp_path: Path) -> None:
    (tmp_path / "VERSION").write_text("0.9.0b8\n", encoding="utf-8")
    (tmp_path / "homeassistant/addon/osprey").mkdir(parents=True)
    (tmp_path / "homeassistant/addon/osprey/config.yaml").write_text('name: Osprey\nversion: "0.9.0b8"\n', encoding="utf-8")
    (tmp_path / "packaging/homebrew").mkdir(parents=True)
    (tmp_path / "packaging/homebrew/osprey.rb").write_text(
        '  version "0.9.0b8"\n  url "https://github.com/grayslawson/osprey/archive/refs/tags/v0.9.0b8.tar.gz"\n',
        encoding="utf-8",
    )
    (tmp_path / "packaging/npm/bin").mkdir(parents=True)
    (tmp_path / "packaging/npm/package.json").write_text('{\n  "version": "0.9.0b8"\n}\n', encoding="utf-8")
    (tmp_path / "packaging/npm/bin/osprey.js").write_text(
        'const image = "ghcr.io/grayslawson/osprey:0.9.0b8";\n', encoding="utf-8"
    )
    (tmp_path / "compose.release.yaml").write_text(
        "image: ${OSPREY_IMAGE:-ghcr.io/grayslawson/osprey:v0.9.0b8}\n", encoding="utf-8"
    )
    (tmp_path / "compose.release-bridge.yaml").write_text(
        "image: ${OSPREY_IMAGE:-ghcr.io/grayslawson/osprey:v0.9.0b8}\n", encoding="utf-8"
    )
    (tmp_path / "packaging/chocolatey").mkdir(parents=True)
    (tmp_path / "packaging/chocolatey/osprey.nuspec").write_text("<version>0.9.0b8</version>\n", encoding="utf-8")
    (tmp_path / "pyunifiwire/src/unifiwire").mkdir(parents=True)
    (tmp_path / "pyunifiwire/pyproject.toml").write_text('version = "0.9.0b8"\n', encoding="utf-8")
    (tmp_path / "pyunifiwire/src/unifiwire/__init__.py").write_text('__version__ = "0.9.0b8"\n', encoding="utf-8")
    (tmp_path / "docs").mkdir(parents=True)
    (tmp_path / "docs/installation.md").write_text(
        "Use ghcr.io/grayslawson/osprey:0.9.0b8 (migrated from osprey:0.9.0b7).\n", encoding="utf-8"
    )

    dry = bv.apply_version(tmp_path, "0.9.0b9", dry_run=True)
    assert len(dry) == 11
    assert (tmp_path / "VERSION").read_text(encoding="utf-8").strip() == "0.9.0b8"

    changed = bv.apply_version(tmp_path, "0.9.0b9")
    assert changed == dry
    assert (tmp_path / "VERSION").read_text(encoding="utf-8").strip() == "0.9.0b9"
    assert 'v0.9.0b9.tar.gz' in (tmp_path / "packaging/homebrew/osprey.rb").read_text(encoding="utf-8")
    # Current version updated while historical mention stays untouched.
    doc = (tmp_path / "docs/installation.md").read_text(encoding="utf-8")
    assert "osprey:0.9.0b9" in doc
    assert "osprey:0.9.0b7" in doc
