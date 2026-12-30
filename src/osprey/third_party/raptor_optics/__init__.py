"""raptor_optics: scene understanding for security cameras (labelled regions from a picture) and a safe Frigate writer.

The common names are importable from here. They load lazily, so ``import raptor_optics`` stays cheap and a vendored copy
that carries only some modules still imports. Everything else lives in the submodules (``geometry``, ``schema``, ...).
"""

from __future__ import annotations

import importlib
from importlib import metadata
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .frigate import (
        Change,
        FrigateClient,
        FrigateError,
        ProfileChange,
        ProfileSettingChange,
        Removal,
        SettingChange,
        Writer,
        WriteRefused,
    )
    from .label import Labeller
    from .labels import LABELS
    from .mapstore import MapStore
    from .providers import (
        ChatProvider,
        DecisionsProvider,
        ProviderAuthError,
        ProviderConfig,
        ProviderCooldownError,
        ProviderError,
        build_provider,
        parse_provider,
    )
    from .tasks import TaskConfig, parse_task
    from .types import Frame, Region

try:
    __version__ = metadata.version("raptor-optics")
except metadata.PackageNotFoundError:  # vendored copy, not installed
    __version__ = "0+vendored"

_EXPORTS = {
    "types": ("Frame", "Region"),
    "providers": (
        "ChatProvider",
        "DecisionsProvider",
        "ProviderAuthError",
        "ProviderConfig",
        "ProviderCooldownError",
        "ProviderError",
        "build_provider",
        "parse_provider",
    ),
    "tasks": ("TaskConfig", "parse_task"),
    "labels": ("LABELS",),
    "label": ("Labeller",),
    "mapstore": ("MapStore",),
    "frigate": ("Change", "FrigateClient", "FrigateError", "ProfileChange", "ProfileSettingChange", "Removal", "SettingChange",
               "Writer", "WriteRefused"),
}
_WHERE = {name: mod for mod, names in _EXPORTS.items() for name in names}
__all__ = ["__version__", *sorted(_WHERE)]


def __getattr__(name: str) -> Any:
    mod = _WHERE.get(name)
    if mod is None:
        raise AttributeError(f"module 'raptor_optics' has no attribute {name!r}")
    value = getattr(importlib.import_module(f".{mod}", __name__), name)
    globals()[name] = value
    return value
