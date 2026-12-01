"""One place that builds Osprey's Frigate writer, so every write gets Frigate's own schema check when it can."""

from __future__ import annotations

import importlib.util
import logging

from ..third_party.raptor_vision.frigate import FrigateClient, FrigateError, Writer

log = logging.getLogger(__name__)


def make_writer(client: FrigateClient, **kw: object) -> Writer:
    """A Writer that checks every fragment against Frigate's schema, when jsonschema is installed and Frigate serves one.

    Otherwise it writes without that extra check (the writer's own checks still apply): a missing schema is not an error.
    """
    validate = False
    if importlib.util.find_spec("jsonschema") is None:
        log.info("jsonschema is not installed: Frigate writes skip the schema check (pip install \"osprey-ptz[validate]\")")
    else:
        try:
            client.schema()
            validate = True
        except FrigateError as exc:
            log.info("Frigate serves no usable config schema (%s): writes skip the schema check", exc)
    return Writer(client, validate_schema=validate, **kw)  # type: ignore[arg-type]
