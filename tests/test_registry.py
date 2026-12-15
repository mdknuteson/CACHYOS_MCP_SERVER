import json
from pathlib import Path

import pytest

from aios.errors import ValidationError
from aios.mcp import registry, validate

SNAP = Path(__file__).parent / "snapshots" / "tools.json"


def test_every_schema_has_handler():
    for name, tool in registry.REGISTRY.items():
        assert callable(tool.fn), name


def test_schemas_match_snapshot():
    snap = json.loads(SNAP.read_text(encoding="utf-8"))
    if not snap:
        pytest.skip("snapshot empty")
    current = {t["name"]: t["inputSchema"] for t in registry.listing()}
    assert current == snap


def test_rejects_unknown_args():
    with pytest.raises(ValidationError):
        validate.check({"properties": {}, "additionalProperties": False}, {"nope": 1})


def test_rejects_missing_required():
    with pytest.raises(ValidationError):
        validate.check({"properties": {"q": {"type": "string"}}, "required": ["q"]}, {})


def test_clamps_maximum():
    schema = {"properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}}}
    assert validate.check(schema, {"limit": 99})["limit"] == 10


def test_coerces_string_int():
    schema = {"properties": {"limit": {"type": "integer"}}}
    assert validate.check(schema, {"limit": "5"})["limit"] == 5


def test_rejects_bad_enum():
    schema = {"properties": {"k": {"type": "string", "enum": ["a", "b"]}}}
    with pytest.raises(ValidationError):
        validate.check(schema, {"k": "c"})
