import json
from typing import Any

from pydantic import BeforeValidator


def coerce_json_value(value: Any) -> Any:
    """Unwrap JSON-stringified structured arguments (arrays/objects) sent by clients."""
    current = value
    for _ in range(4):
        if not isinstance(current, str):
            return current
        trimmed = current.strip()
        if not trimmed:
            return current
        if trimmed[0] not in "[{":
            return current
        try:
            parsed = json.loads(trimmed)
        except (ValueError, TypeError):
            return current
        if parsed == current:
            return current
        current = parsed
    return current


def coerce_json_list(value: Any) -> Any:
    coerced = coerce_json_value(value)
    return coerced if isinstance(coerced, list) else value


def coerce_json_object(value: Any) -> Any:
    coerced = coerce_json_value(value)
    return coerced if isinstance(coerced, dict) else value


def default_on_none(default: Any) -> BeforeValidator:
    """Fall back to the handler default when an optional non-nullable arg is null."""
    def _replace(value: Any) -> Any:
        return default if value is None else value

    return BeforeValidator(_replace)
