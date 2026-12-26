"""Sidecar Pydantic model parity with JSON Schema and validation edge cases."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from pydantic import ValidationError

from autoposter.core.models import Sidecar

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _load_fixture_pair() -> tuple[dict[str, Any], dict[str, Any]]:
    schema = json.loads((FIXTURES / "sidecar_schema.json").read_text(encoding="utf-8"))
    example = json.loads((FIXTURES / "sidecar_khmer.json").read_text(encoding="utf-8"))
    return schema, example


def test_khmer_fixture_passes_both_json_schema_and_pydantic() -> None:
    schema, example = _load_fixture_pair()
    jsonschema.validate(instance=example, schema=schema)
    parsed = Sidecar.model_validate(example)
    assert parsed.title == "រឿងនិទានខ្មែរ ភាគ ១ 🌾"
    assert parsed.hashtags == ["ខ្មែរ", "animation"]
    assert parsed.targets.youtube is not None
    assert parsed.targets.youtube.made_for_kids is False
    assert parsed.scheduled_at is not None
    assert parsed.scheduled_at.utcoffset() is not None


def test_pydantic_generated_keys_match_documented_schema() -> None:
    schema, _ = _load_fixture_pair()
    assert set(Sidecar.model_fields.keys()) == set(schema["properties"].keys())
    yt_cls = Sidecar.model_fields["targets"].annotation
    assert yt_cls is not None
    for target_name in ("youtube", "facebook", "tiktok"):
        target_schema_props = set(
            schema["properties"]["targets"]["properties"][target_name]["properties"].keys()
        )
        target_field = yt_cls.model_fields[target_name]
        # Extract the non-None model type from Optional[TargetModel].
        args = [a for a in getattr(target_field.annotation, "__args__", ()) if a is not type(None)]
        model_cls = args[0]
        assert set(model_cls.model_fields.keys()) == target_schema_props


@pytest.mark.parametrize(
    ("mutator", "label"),
    [
        (lambda d: d.update({"scheduled_at": "2027-01-05T19:00:00"}), "naive datetime"),
        (lambda d: d.update({"scheduled_at": "2027-01-05"}), "date without time"),
        (lambda d: d.update({"unexpected": 123}), "unknown top-level field"),
        (lambda d: d["targets"]["youtube"].update({"extra": True}), "unknown target field"),
        (lambda d: d["targets"]["youtube"].pop("made_for_kids"), "missing made_for_kids"),
        (lambda d: d["targets"]["youtube"].update({"title": "ក" * 101}), "yt title > 100"),
        (lambda d: d.update({"hashtags": ["#khmer"]}), "hashtag with hash"),
        (lambda d: d.update({"hashtags": ["two words"]}), "hashtag with space"),
        (lambda d: d.update({"thumbnail": "../evil.jpg"}), "thumbnail traversal"),
        (lambda d: d.update({"thumbnail": "sub/thumb.jpg"}), "thumbnail subdir"),
        (lambda d: d.update({"schema_version": 2}), "wrong schema version"),
        (lambda d: d.update({"targets": {}}), "empty targets"),
    ],
)
def test_invalid_sidecars_rejected(mutator: Any, label: str) -> None:
    _, example = _load_fixture_pair()
    mutator(example)
    with pytest.raises(ValidationError, match=r".+"):
        Sidecar.model_validate(example)
    assert label
