"""The Osprey release version, read from the single source of truth.

``VERSION`` at the repository root is that source. A checkout, the container
(/opt/osprey/VERSION) and the Nix package all carry the file above
src/; the wheel carries it as package metadata instead.
"""

from __future__ import annotations

import os
from importlib import metadata
from pathlib import Path


def get_version() -> str:
    here = Path(__file__).resolve()
    # src/osprey/version.py: the root is two levels up in a checkout, the image and Nix; try one more for odd mounts.
    for parent in here.parents[2:4]:
        try:
            text = (parent / "VERSION").read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            return text
    try:
        return metadata.version("osprey-ptz")
    except metadata.PackageNotFoundError:
        return os.environ.get("OSPREY_VERSION", "").strip() or "unknown"
