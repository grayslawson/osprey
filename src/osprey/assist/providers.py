"""Model providers for Osprey Assist: OpenAI-style chat and OpenRouter-style decisions.

The implementation is raptor-optics's (``third_party/raptor_optics/providers.py``); this module keeps the old import path.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from ..third_party.raptor_optics.providers import (
    Budget,
    ChatProvider,
    DecisionsProvider,
    ModelReply,
    ProviderAuthError,
    ProviderConfig,
    ProviderCooldownError,
    ProviderError,
    build_provider,
    parse_provider,
)

MAX_DEBUG_BYTES = 5_000_000


def debug_prompts(provider: ChatProvider | DecisionsProvider, path: Path) -> None:
    """Record every prompt and reply of this provider to ``path`` (JSON lines, no pictures). Opt-in: ``privacy.debug_prompts``.

    Wrapping the provider covers every caller, including raptor-optics's Labeller. shortcut: one file, replaced by a fresh
    one at 5 MB (the old one becomes ``.1``); a rotating logger when anyone needs more history.
    """
    def write(task: str, prompt: Any, reply: Any) -> None:
        try:
            if path.exists() and path.stat().st_size > MAX_DEBUG_BYTES:
                os.replace(path, path.with_suffix(".1.jsonl"))
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": time.time(), "provider": provider.name, "task": task, "prompt": prompt,
                                     "reply": reply}, default=str) + "\n")
        except OSError:
            pass  # debugging aid only: never break a model call for it

    if isinstance(provider, ChatProvider):
        chat = provider.complete

        def complete(model: str, system: str, user_text: str, images: list[bytes], schema: dict[str, Any] | None) -> ModelReply:
            out = chat(model, system, user_text, images, schema)
            write("chat", {"model": model, "system": system, "text": user_text, "images": len(images)}, out.data)
            return out

        provider.complete = complete  # type: ignore[method-assign]
    else:
        decide = provider.decide

        def decide_wrapped(model: str, state: list[str | bytes], questions: dict[str, Any]) -> ModelReply:
            out = decide(model, state, questions)
            write("decide", {"model": model, "state": [x if isinstance(x, str) else "<image>" for x in state],
                             "questions": questions}, out.data)
            return out

        provider.decide = decide_wrapped  # type: ignore[method-assign]


__all__ = [
    "debug_prompts",
    "Budget",
    "ChatProvider",
    "DecisionsProvider",
    "ModelReply",
    "ProviderAuthError",
    "ProviderConfig",
    "ProviderCooldownError",
    "ProviderError",
    "build_provider",
    "parse_provider",
]
