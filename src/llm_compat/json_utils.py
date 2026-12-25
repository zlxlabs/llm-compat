from __future__ import annotations

import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"```(?:\w*)\s*\n(.*?)\n\s*```", re.DOTALL)


def parse_json(raw: str) -> Any:
    if not raw or not raw.strip():
        raise ValueError("Empty input")

    text = raw.strip()

    fence_match = _CODE_FENCE_RE.search(text)
    if fence_match:
        text = fence_match.group(1).strip()

    def reject_constant(value: str) -> None:
        raise ValueError(f"Non-standard JSON constant: {value}")

    try:
        return json.loads(text, parse_constant=reject_constant)
    except json.JSONDecodeError as e:
        raise ValueError(f"Failed to parse JSON: {e}") from e


def _find_list_field(model_cls: type[BaseModel]) -> str | None:
    for name, field_info in model_cls.model_fields.items():
        annotation = field_info.annotation
        if (
            annotation is not None
            and hasattr(annotation, "__origin__")
            and annotation.__origin__ is list
        ):
            return name
    return None


def _clean_schema_for_strict(schema: dict[str, Any], path: str = "$") -> dict[str, Any]:
    # OpenAI Structured Outputs strict=True requires all properties in required and
    # rejects default metadata (otherwise HTTP 400, Refs #88). Pydantic defaulted
    # fields are therefore still expected to be supplied by the model.
    schema.pop("title", None)
    schema.pop("default", None)
    properties = schema.get("properties")
    if schema.get("type") == "object" or properties is not None:
        additional = schema.get("additionalProperties", False)
        if additional is not False or (
            properties is None and schema.get("additionalProperties") is not False
        ):
            raise ValueError(f"unsupported_strict_schema: dynamic object at {path}")
        schema["additionalProperties"] = False
        if properties is not None:
            schema["required"] = list(dict.fromkeys([*schema.get("required", []), *properties]))
            for name, prop in properties.items():
                _clean_schema_for_strict(prop, f"{path}.{name}")
    if isinstance(schema.get("items"), dict):
        _clean_schema_for_strict(schema["items"], f"{path}[]")
    for index, item in enumerate(schema.get("prefixItems", [])):
        _clean_schema_for_strict(item, f"{path}.prefixItems[{index}]")
    for name, definition in schema.get("$defs", {}).items():
        _clean_schema_for_strict(definition, f"{path}.$defs.{name}")
    for keyword in ("anyOf", "oneOf", "allOf"):
        for index, branch in enumerate(schema.get(keyword, [])):
            _clean_schema_for_strict(branch, f"{path}.{keyword}[{index}]")
    return schema


def pydantic_to_json_schema(
    model_cls: type[BaseModel],
    *,
    name: str | None = None,
) -> dict[str, Any]:
    schema = model_cls.model_json_schema()
    _clean_schema_for_strict(schema)
    return {
        "name": name or model_cls.__name__,
        "strict": True,
        "schema": schema,
    }


def parse_json_model(raw: str, model_cls: type[T]) -> T:
    data = parse_json(raw)

    if isinstance(data, list):
        list_field = _find_list_field(model_cls)
        if list_field:
            data = {list_field: data}

    try:
        return model_cls.model_validate(data)
    except ValidationError as e:
        raise ValueError(f"Pydantic validation failed: {e}") from e
