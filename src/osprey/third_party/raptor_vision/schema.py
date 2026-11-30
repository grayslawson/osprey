"""Validate a config fragment against Frigate's own schema (``FrigateClient.schema()``). Needs ``raptor-vision[validate]``.

``validate_fragment(schema, ("cameras", "front", "zones", "rv_a"), {...})`` walks the schema down the path (following
``$ref``, ``anyOf`` and ``additionalProperties``), then checks the value. Returns human-readable errors, empty when fine.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def _resolve(defs: dict[str, Any], node: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in node:
        node = defs[node["$ref"].rsplit("/", 1)[-1]]
    if "anyOf" in node:
        for branch in node["anyOf"]:
            if branch.get("type") != "null":
                return _resolve(defs, branch)
    return node


def _step(defs: dict[str, Any], node: dict[str, Any], key: str) -> dict[str, Any] | None:
    node = _resolve(defs, node)
    props = node.get("properties") or {}
    if key in props:
        return _resolve(defs, props[key])
    extra = node.get("additionalProperties")
    return _resolve(defs, extra) if isinstance(extra, dict) else None


def validate_fragment(schema: dict[str, Any], path: Sequence[str], value: Any) -> list[str]:
    try:
        from jsonschema import Draft202012Validator
    except ImportError as exc:
        raise ImportError('schema validation needs the extra: pip install "raptor-vision[validate]"') from exc
    defs = schema.get("$defs", {})
    node: dict[str, Any] | None = schema
    for key in path:
        node = _step(defs, node, key) if node is not None else None
    where = ".".join(path)
    if node is None:
        return [f"{where}: not in this Frigate's schema"]
    return [f"{where}: {e.message}" for e in Draft202012Validator({**node, "$defs": defs}).iter_errors(value)]
