"""Validate a config fragment against Frigate's own schema (``FrigateClient.schema()``). Needs ``raptor-optics[validate]``.

``validate_fragment(schema, ("cameras", "front", "zones", "rv_a"), {...})`` walks the schema down the path (following
``$ref``, ``anyOf`` and ``additionalProperties``), then checks the value. Returns human-readable errors, empty when fine.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _deref(defs: dict[str, Any], node: dict[str, Any]) -> dict[str, Any] | None:
    seen: set[str] = set()
    while "$ref" in node:
        ref = str(node["$ref"]).rsplit("/", 1)[-1]
        if ref in seen or ref not in defs or not isinstance(defs[ref], dict):
            return None
        seen.add(ref)
        node = defs[ref]
    return node


def _resolve(defs: dict[str, Any], node: dict[str, Any]) -> dict[str, Any] | None:
    cur = _deref(defs, node)
    if cur is None:
        return None
    if "anyOf" in cur and isinstance(cur["anyOf"], list):
        candidates = [b for b in cur["anyOf"] if isinstance(b, dict) and b.get("type") != "null"]
        for branch in candidates:
            resolved = _resolve(defs, branch)
            if resolved is not None and ("properties" in resolved or isinstance(resolved.get("additionalProperties"), dict)):
                return resolved
        for branch in candidates:
            if (resolved := _resolve(defs, branch)) is not None:
                return resolved
    return cur


def _step(defs: dict[str, Any], node: dict[str, Any], key: str) -> dict[str, Any] | None:
    cur = _resolve(defs, node)
    if cur is None:
        return None
    props = cur.get("properties") or {}
    if key in props and isinstance(props[key], dict):
        return _deref(defs, props[key])
    extra = cur.get("additionalProperties")
    return _deref(defs, extra) if isinstance(extra, dict) else None


def validate_fragment(schema: dict[str, Any], path: Sequence[str], value: Any) -> list[str]:
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise ImportError('schema validation needs the extra: pip install "raptor-optics[validate]"') from exc
    defs = schema.get("$defs", {})
    node: dict[str, Any] | None = schema
    for key in path:
        node = _step(defs, node, key) if node is not None else None
    where = ".".join(path)
    if node is None:
        return [f"{where}: not in this Frigate's schema"]
    return [f"{where}: {e.message}" for e in Draft202012Validator({**node, "$defs": defs}).iter_errors(value)]
