"""inputSchema enforcement. Every schema already says additionalProperties: false."""
from __future__ import annotations

from typing import Any

from aios.errors import ValidationError


def check(schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            raise ValidationError(f"missing required argument: {key}")
    if schema.get("additionalProperties") is False:
        extra = set(args) - set(props)
        if extra:
            raise ValidationError(f"unknown arguments: {sorted(extra)}")
    out = dict(args)
    for key, value in out.items():
        spec = props.get(key) or {}
        if "enum" in spec and value not in spec["enum"]:
            raise ValidationError(f"{key} must be one of {spec['enum']}")
        kind = spec.get("type")
        try:
            if kind == "integer" and not isinstance(value, bool):
                out[key] = int(value)
            elif kind == "number":
                out[key] = float(value)
            elif kind == "boolean" and isinstance(value, str):
                out[key] = value.lower() in ("1", "true", "yes")
            elif kind == "string":
                out[key] = str(value)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"{key} is not a valid {kind}") from exc
        if kind in ("integer", "number"):
            if "minimum" in spec and out[key] < spec["minimum"]:
                out[key] = spec["minimum"]
            if "maximum" in spec and out[key] > spec["maximum"]:
                out[key] = spec["maximum"]
    return out
