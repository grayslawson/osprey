#!/usr/bin/env python3
"""Unified PEP 440 version calculation and synchronization for Osprey.

``VERSION`` at the repository root is the single source of truth. This script
computes the next release or nightly version (strictly PEP 440 ordered) and
updates every manifest and URL checked by ``scripts/validate-repo.sh``.

Examples:
    python3 scripts/bump_version.py next-nightly
    python3 scripts/bump_version.py next-nightly --date 20261230
    python3 scripts/bump_version.py next-release --from-commits
    python3 scripts/bump_version.py set 0.9.0b9 --dry-run
    python3 scripts/bump_version.py set 0.9.0
    python3 scripts/bump_version.py nuget 0.9.0b9.dev20261230
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PEP440_RE = re.compile(
    r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:(?P<pre_label>a|b|rc)(?P<pre_num>\d+))?"
    r"(?:\.dev(?P<dev_num>\d+))?$"
)

# Files whose version string must exactly match VERSION (mirrored from scripts/validate-repo.sh).
MANIFEST_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "homeassistant/addon/osprey/config.yaml",
        re.compile(r'^(version: ")([^"]+)(")$', re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "packaging/homebrew/osprey.rb",
        re.compile(r'^(  version ")([^"]+)(")$', re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "packaging/npm/package.json",
        re.compile(r'("version": ")([^"]+)(")', re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "packaging/npm/bin/osprey.js",
        re.compile(r'(ghcr\.io/grayslawson/osprey:)([^"]+)(")', re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "compose.release.yaml",
        re.compile(r"(OSPREY_IMAGE:-ghcr\.io/grayslawson/osprey:v)([^}]+)(})", re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "compose.release-bridge.yaml",
        re.compile(r"(OSPREY_IMAGE:-ghcr\.io/grayslawson/osprey:v)([^}]+)(})", re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "packaging/chocolatey/osprey.nuspec",
        re.compile(r"(<version>)([^<]+)(</version>)", re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "pyunifiwire/pyproject.toml",
        re.compile(r'^(version = ")([^"]+)(")$', re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
    (
        "pyunifiwire/src/unifiwire/__init__.py",
        re.compile(r'^(__version__ = ")([^"]+)(")$', re.MULTILINE),
        r"\g<1>{version}\g<3>",
    ),
]

PROSE_PATHS = [
    ".env.example",
    "README.md",
    "packaging/README.md",
    "packaging/npm/README.md",
    "packaging/homebrew/osprey.rb",
]

SPELLED_PREFIX_RE = re.compile(
    r"((?:osprey[:/]v?|download/v|tags/v|-cli-|ptz-))(\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?(?:\.dev\d+)?)\b"
)

CONVENTIONAL_RE = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]+)\))?(?P<bang>!)?:\s*(?P<desc>.+)$"
)

RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?$")

_PRE_ORDER = {"a": 1, "b": 2, "rc": 3, None: 4}


@dataclass(frozen=True)
class ParsedVersion:
    major: int
    minor: int
    patch: int
    pre_label: str | None = None
    pre_num: int | None = None
    dev_num: int | None = None

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.pre_label is not None and self.pre_num is not None:
            base = f"{base}{self.pre_label}{self.pre_num}"
        if self.dev_num is not None:
            base = f"{base}.dev{self.dev_num}"
        return base

    def sort_key(self) -> tuple[int, int, int, int, int, int, int]:
        """Return a total-order key matching PEP 440 ordering."""
        pre_rank = _PRE_ORDER[self.pre_label]
        pre_n = self.pre_num if self.pre_num is not None else 0
        # Non-dev releases sort after dev releases with the same base+pre.
        is_non_dev = 1 if self.dev_num is None else 0
        dev_n = self.dev_num if self.dev_num is not None else 0
        return (self.major, self.minor, self.patch, pre_rank, pre_n, is_non_dev, dev_n)


def parse_version(raw: str) -> ParsedVersion:
    text = raw.strip()
    if text.startswith("v"):
        text = text[1:]
    match = PEP440_RE.fullmatch(text)
    if not match:
        raise ValueError(
            f"Invalid PEP 440 version {raw!r}; expected MAJOR.MINOR.PATCH[aN|bN|rcN][.devM]"
        )
    pre_label = match.group("pre_label")
    pre_num = int(match.group("pre_num")) if match.group("pre_num") is not None else None
    dev_num = int(match.group("dev_num")) if match.group("dev_num") is not None else None
    return ParsedVersion(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        pre_label=pre_label,
        pre_num=pre_num,
        dev_num=dev_num,
    )


def next_nightly(raw: str, date_str: str | None = None) -> str:
    """Compute a PEP 440 nightly version strictly greater than ``raw``.

    - ``0.9.0b8`` -> ``0.9.0b9.devYYYYMMDD`` (sorts after 0.9.0b8, before 0.9.0b9)
    - ``0.9.0``   -> ``0.9.1.devYYYYMMDD``   (sorts after 0.9.0, before 0.9.1)
    - ``0.9.0b9.dev20261229`` -> ``0.9.0b9.dev20261230``
    """
    ver = parse_version(raw)
    stamp = date_str or dt.datetime.now(dt.UTC).strftime("%Y%m%d")
    if not re.fullmatch(r"\d{8,14}", stamp):
        raise ValueError(f"Nightly date stamp must be 8-14 digits (YYYYMMDD[HHMMSS]), got {stamp!r}")
    dev_num = int(stamp)

    if ver.dev_num is not None:
        return str(
            ParsedVersion(ver.major, ver.minor, ver.patch, ver.pre_label, ver.pre_num, dev_num)
        )
    if ver.pre_label is not None and ver.pre_num is not None:
        return str(
            ParsedVersion(ver.major, ver.minor, ver.patch, ver.pre_label, ver.pre_num + 1, dev_num)
        )
    return str(ParsedVersion(ver.major, ver.minor, ver.patch + 1, dev_num=dev_num))


def classify_commits(messages: list[str]) -> str:
    """Classify Conventional Commit messages into major/minor/patch/none.

    Mirrors ``cliff.toml``:
    - Breaking (``!`` or ``BREAKING CHANGE:``/``BREAKING-CHANGE:``) -> ``major``
    - ``feat`` -> ``minor``
    - ``fix``, ``perf``, ``sec``, ``security``, ``packaging``, or non-deps ``build`` -> ``patch``
    - ``chore``, ``ci``, ``test``, ``style``, ``refactor``, ``docs``, ``build(deps...)`` -> ``none``
    """
    impact = "none"
    rank = {"none": 0, "patch": 1, "minor": 2, "major": 3}

    for msg in messages:
        lines = [line.strip() for line in msg.splitlines() if line.strip()]
        if not lines:
            continue
        subject = lines[0]
        body = "\n".join(lines[1:])

        if re.search(r"^(BREAKING CHANGE|BREAKING-CHANGE):", body, re.MULTILINE):
            return "major"

        match = CONVENTIONAL_RE.match(subject)
        if not match:
            continue
        ctype = match.group("type")
        scope = match.group("scope") or ""
        bang = bool(match.group("bang"))

        if bang:
            return "major"

        if ctype == "build" and scope.startswith("deps"):
            continue

        candidate = "none"
        if ctype == "feat":
            candidate = "minor"
        elif ctype in {"fix", "perf", "sec", "security", "packaging", "build"}:
            candidate = "patch"

        if rank[candidate] > rank[impact]:
            impact = candidate

    return impact


def next_release(raw: str, bump: str, *, channel: str = "auto") -> str:
    """Compute the next release version from ``raw`` and a bump kind.

    ``channel`` controls pre-release behavior:
    - ``auto`` (default): if ``raw`` is a pre-release, keep advancing that
      pre-release series (e.g. ``0.9.0b8`` -> ``0.9.0b9``) unless ``bump``
      explicitly asks for ``alpha``, ``beta``, ``rc``, or ``final``.
    - ``stable``: always emit a final ``MAJOR.MINOR.PATCH`` version.
    """
    ver = parse_version(raw)
    if bump == "none":
        raise ValueError("No releasable commits found")

    if bump == "final":
        return str(ParsedVersion(ver.major, ver.minor, ver.patch))

    if bump in {"alpha", "beta", "rc"}:
        label = {"alpha": "a", "beta": "b", "rc": "rc"}[bump]
        if ver.pre_label == label and ver.pre_num is not None:
            return str(ParsedVersion(ver.major, ver.minor, ver.patch, label, ver.pre_num + 1))
        if ver.pre_label is not None and _PRE_ORDER[label] > _PRE_ORDER[ver.pre_label]:
            return str(ParsedVersion(ver.major, ver.minor, ver.patch, label, 1))
        return str(ParsedVersion(ver.major, ver.minor, ver.patch + 1, label, 1))

    if channel == "auto" and ver.pre_label is not None and ver.pre_num is not None:
        return str(ParsedVersion(ver.major, ver.minor, ver.patch, ver.pre_label, ver.pre_num + 1))

    if bump == "major":
        if ver.major == 0 and channel != "stable":
            return str(ParsedVersion(0, ver.minor + 1, 0))
        return str(ParsedVersion(ver.major + 1, 0, 0))
    if bump == "minor":
        return str(ParsedVersion(ver.major, ver.minor + 1, 0))
    if bump == "patch":
        if ver.pre_label is not None:
            return str(ParsedVersion(ver.major, ver.minor, ver.patch))
        return str(ParsedVersion(ver.major, ver.minor, ver.patch + 1))
    raise ValueError(f"Unsupported bump kind: {bump!r}")


def to_nuget_version(raw: str) -> str:
    """Convert a PEP 440 version into a NuGet / Chocolatey SemVer2 version."""
    ver = parse_version(raw)
    base = f"{ver.major}.{ver.minor}.{ver.patch}"
    labels = []
    if ver.pre_label is not None and ver.pre_num is not None:
        word = {"a": "alpha", "b": "beta", "rc": "rc"}[ver.pre_label]
        labels.append(f"{word}{ver.pre_num}")
    if ver.dev_num is not None:
        labels.append(f"dev{ver.dev_num}" if labels else f"dev.{ver.dev_num}")
    if not labels:
        return base
    return f"{base}-{'-'.join(labels)}"


def _git_commits_since_last_tag(root: Path) -> tuple[str | None, list[str]]:
    tags_proc = subprocess.run(
        ["git", "tag", "--sort=-creatordate"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    last_tag = next(
        (t.strip() for t in tags_proc.stdout.splitlines() if RELEASE_TAG_RE.fullmatch(t.strip())),
        None,
    )
    rev_range = f"{last_tag}..HEAD" if last_tag else "HEAD"
    log_proc = subprocess.run(
        ["git", "log", rev_range, "--format=%B%x1e"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    messages = [chunk.strip() for chunk in log_proc.stdout.split("\x1e") if chunk.strip()]
    return last_tag, messages


def apply_version(root: Path, new_version: str, *, dry_run: bool = False) -> list[str]:
    """Update VERSION and every synced manifest/URL in ``root``. Returns changed paths."""
    parsed = parse_version(new_version)
    canonical = str(parsed)
    version_file = root / "VERSION"
    old_version = version_file.read_text(encoding="utf-8").strip()
    changed: list[str] = []

    def _record(rel: str, old_text: str, new_text: str) -> None:
        if new_text != old_text:
            if rel not in changed:
                changed.append(rel)
            if not dry_run:
                (root / rel).write_text(new_text, encoding="utf-8")

    _record("VERSION", version_file.read_text(encoding="utf-8"), f"{canonical}\n")

    for rel, pattern, template in MANIFEST_PATTERNS:
        path = root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if not pattern.search(text):
            raise RuntimeError(f"Expected version pattern not found in {rel}")
        updated = pattern.sub(template.format(version=canonical), text, count=1)
        _record(rel, text, updated)

    prose_candidates = list(PROSE_PATHS)
    docs_dir = root / "docs"
    if docs_dir.is_dir():
        prose_candidates.extend(str(p.relative_to(root)) for p in sorted(docs_dir.rglob("*.md")))

    seen: set[str] = set()
    for rel in prose_candidates:
        if rel in seen:
            continue
        seen.add(rel)
        path = root / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")

        def _replace_spelled(match: re.Match[str], _old: str = old_version) -> str:
            if match.group(2) == _old:
                return f"{match.group(1)}{canonical}"
            return match.group(0)

        updated = SPELLED_PREFIX_RE.sub(_replace_spelled, text)
        _record(rel, text, updated)

    return changed


def _read_repo_version(root: Path) -> str:
    return (root / "VERSION").read_text(encoding="utf-8").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Osprey version calculation and sync tool")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root containing VERSION (default: parent of scripts/)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_nightly = sub.add_parser("next-nightly", help="Print the next PEP 440 nightly version")
    p_nightly.add_argument("--from-version", help="Override current VERSION")
    p_nightly.add_argument("--date", help="Date stamp YYYYMMDD[HHMMSS] (default: current UTC date)")

    p_rel = sub.add_parser("next-release", help="Compute the next release version")
    p_rel.add_argument("--from-version", help="Override current VERSION")
    p_rel.add_argument(
        "--from-commits",
        action="store_true",
        help="Infer bump level from Conventional Commits since the last v* tag",
    )
    p_rel.add_argument(
        "--bump",
        choices=["major", "minor", "patch", "alpha", "beta", "rc", "final"],
        help="Explicit bump kind",
    )
    p_rel.add_argument(
        "--channel",
        choices=["auto", "stable"],
        default="auto",
        help="auto keeps advancing pre-releases; stable emits MAJOR.MINOR.PATCH",
    )

    p_set = sub.add_parser("set", help="Synchronize VERSION and all manifests to a version")
    p_set.add_argument("version", help="Target PEP 440 version")
    p_set.add_argument("--dry-run", action="store_true", help="Print files that would change")

    p_nuget = sub.add_parser("nuget", help="Convert a PEP 440 version to NuGet SemVer2")
    p_nuget.add_argument("version", help="PEP 440 version to convert")

    args = parser.parse_args(argv)
    root: Path = args.root.resolve()

    if args.command == "next-nightly":
        base = args.from_version or _read_repo_version(root)
        print(next_nightly(base, args.date))
        return 0

    if args.command == "next-release":
        base = args.from_version or _read_repo_version(root)
        if args.from_commits:
            _, messages = _git_commits_since_last_tag(root)
            impact = classify_commits(messages)
            if impact == "none":
                return 0
            print(next_release(base, impact, channel=args.channel))
            return 0
        if not args.bump:
            parser.error("next-release requires --from-commits or --bump")
        print(next_release(base, args.bump, channel=args.channel))
        return 0

    if args.command == "set":
        changed = apply_version(root, args.version, dry_run=args.dry_run)
        if not changed:
            print(f"Already at {args.version}")
        else:
            verb = "Would update" if args.dry_run else "Updated"
            print(f"{verb} {len(changed)} file(s) to {args.version}:")
            for rel in changed:
                print(f"  {rel}")
        return 0

    if args.command == "nuget":
        print(to_nuget_version(args.version))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
