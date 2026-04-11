from __future__ import annotations

from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from typing import Any

from .contracts import ControlEvent


CONTROL_EVENT_SCHEMA_VERSION = 2


def _normalize(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if is_dataclass(value):
        return _normalize(asdict(value))
    if isinstance(value, dict):
        return {str(key): _normalize(val) for key, val in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def event_to_dict(event: ControlEvent) -> dict[str, Any]:
    if int(event.schema) != CONTROL_EVENT_SCHEMA_VERSION:
        raise ValueError(
            f"ControlEvent schema version mismatch: got {event.schema}, expected {CONTROL_EVENT_SCHEMA_VERSION}"
        )
    return _normalize(event)
