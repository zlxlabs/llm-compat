"""Tests for JSON response cleaning, Pydantic validation, and schema conversion."""
from __future__ import annotations

import pytest
from pydantic import BaseModel

from llm_compat.json_utils import (
    parse_json,
    parse_json_model,
    pydantic_to_json_schema,
)


class TagResult(BaseModel):
    tags: list[str]


class SimpleResult(BaseModel):
    name: str
    score: float


class TestParseJson:
    def test_plain_json(self) -> None:
        assert parse_json('{"key": "value"}') == {"key": "value"}

    def test_code_fence_json(self) -> None:
        raw = '```json\n{"key": "value"}\n```'
        assert parse_json(raw) == {"key": "value"}

    def test_code_fence_no_lang(self) -> None:
        raw = '```\n{"key": "value"}\n```'
        assert parse_json(raw) == {"key": "value"}

    def test_whitespace_around(self) -> None:
        assert parse_json('  \n{"a": 1}\n  ') == {"a": 1}

    def test_bare_list(self) -> None:
        assert parse_json('["a", "b"]') == ["a", "b"]

    def test_code_fence_with_list(self) -> None:
        raw = '```json\n["a", "b"]\n```'
        assert parse_json(raw) == ["a", "b"]

    def test_invalid_json_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_json("not json at all")

    def test_empty_string_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_json("")

    def test_nested_code_fence(self) -> None:
        raw = 'Some text\n```json\n{"key": "value"}\n```\nMore text'
        assert parse_json(raw) == {"key": "value"}

    def test_multiple_code_fences_takes_first(self) -> None:
        raw = '```json\n{"a": 1}\n```\n```json\n{"b": 2}\n```'
        assert parse_json(raw) == {"a": 1}


class TestParseJsonModel:
    def test_valid_object(self) -> None:
        result = parse_json_model('{"tags": ["python", "ai"]}', TagResult)
        assert isinstance(result, TagResult)
        assert result.tags == ["python", "ai"]

    def test_code_fence_wrapped(self) -> None:
        raw = '```json\n{"tags": ["test"]}\n```'
        result = parse_json_model(raw, TagResult)
        assert result.tags == ["test"]

    def test_bare_list_auto_wraps(self) -> None:
        raw = '["python", "ai"]'
        result = parse_json_model(raw, TagResult)
        assert result.tags == ["python", "ai"]

    def test_validation_error_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_json_model('{"name": 123}', TagResult)

    def test_non_list_model_no_wrap(self) -> None:
        result = parse_json_model('{"name": "test", "score": 9.5}', SimpleResult)
        assert result.name == "test"
        assert result.score == 9.5


class NestedModel(BaseModel):
    name: str
    items: list[str]
    score: float | None = None


class TestPydanticToJsonSchema:
    def test_simple_model(self) -> None:
        schema = pydantic_to_json_schema(TagResult)
        assert schema["name"] == "TagResult"
        assert schema["strict"] is True
        assert "schema" in schema
        props = schema["schema"]["properties"]
        assert "tags" in props

    def test_nested_model(self) -> None:
        schema = pydantic_to_json_schema(NestedModel)
        assert schema["name"] == "NestedModel"
        props = schema["schema"]["properties"]
        assert "name" in props
        assert "items" in props
        assert "score" in props

    def test_schema_is_valid_json_schema(self) -> None:
        schema = pydantic_to_json_schema(SimpleResult)
        inner = schema["schema"]
        assert inner["type"] == "object"
        assert "properties" in inner
        assert "required" in inner

    def test_custom_name(self) -> None:
        schema = pydantic_to_json_schema(TagResult, name="MyCustomName")
        assert schema["name"] == "MyCustomName"


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_reject_nonstandard_constants(constant: str) -> None:
    with pytest.raises(ValueError):
        parse_json('{"a": ' + constant + '}')


def test_inline_compositions_and_dynamic_objects() -> None:
    from llm_compat.json_utils import _clean_schema_for_strict

    schema = {"anyOf": [{"type": "array", "items": {"oneOf": [
        {"type": "object", "properties": {"default": {"type": "string", "default": "x"}}}
    ]}}], "allOf": [{"type": "object", "properties": {"title": {"type": "string"}}}]}
    _clean_schema_for_strict(schema)
    obj = schema["anyOf"][0]["items"]["oneOf"][0]
    assert obj["required"] == ["default"]
    assert obj["properties"]["default"] == {"type": "string"}
    assert schema["allOf"][0]["required"] == ["title"]
    for extra in (True, {}, {"type": "integer"}):
        with pytest.raises(ValueError, match="unsupported_strict_schema.*scores"):
            _clean_schema_for_strict({"type": "object", "properties": {
                "scores": {"type": "object", "additionalProperties": extra}
            }})
    with pytest.raises(ValueError, match="unsupported_strict_schema"):
        _clean_schema_for_strict({"type": "object"})


async def test_strict_schema_outbound_and_mapping_fail_fast() -> None:
    import json

    import httpx
    from pydantic import Field

    from llm_compat import LLMClient

    class Inner(BaseModel):
        title: str = ""
        default: int = 0

    class Payload(BaseModel):
        name: str
        note: str = ""
        x: int | None = None
        tags: list[str] = Field(default_factory=list)
        nested: Inner

    class Mapping(BaseModel):
        scores: dict[str, int]

    class Outer(BaseModel):
        nested: Mapping | None = None

    Payload.model_rebuild()
    Outer.model_rebuild()
    requests: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content":
            '{"name":"a","nested":{"title":"","default":0}}'},
            "finish_reason": "stop"}]})

    async with LLMClient(base_url="https://example.test/v1", api_key="x") as client:
        client._http = httpx.AsyncClient(
            base_url="https://example.test/v1", transport=httpx.MockTransport(handle)
        )
        await client.chat_json("gpt-5-mini", [], schema=Payload)
        with pytest.raises(ValueError, match="unsupported_strict_schema.*scores"):
            await client.chat_json("gpt-5-mini", [], schema=Outer)

    assert len(requests) == 1
    schema = json.loads(requests[0])["response_format"]["json_schema"]["schema"]
    assert set(schema["required"]) == {"name", "note", "x", "tags", "nested"}
    assert {"type": "null"} in schema["properties"]["x"]["anyOf"]
    inner = schema["$defs"]["Inner"]
    assert set(inner["required"]) == {"title", "default"}
    assert set(inner["properties"]) == {"title", "default"}
    for obj in (schema, inner):
        assert obj["additionalProperties"] is False
        assert "title" not in obj and "default" not in obj
        for prop in obj["properties"].values():
            assert "title" not in prop and "default" not in prop


def test_prefix_items_normalization_and_dynamic_mapping() -> None:
    from llm_compat.json_utils import _clean_schema_for_strict

    schema = {"type": "array", "prefixItems": [
        {"type": "object", "title": "Record", "properties": {
            "title": {"type": "string", "title": "Title", "default": ""},
            "default": {"type": "integer", "default": 0},
        }},
        {"type": "null"},
    ]}
    _clean_schema_for_strict(schema)
    obj = schema["prefixItems"][0]
    assert obj["required"] == ["title", "default"]
    assert obj["additionalProperties"] is False
    assert "title" not in obj
    assert obj["properties"] == {"title": {"type": "string"}, "default": {"type": "integer"}}
    assert schema["prefixItems"][1] == {"type": "null"}

    class TupleMapping(BaseModel):
        pair: tuple[str, dict[str, int]]

    with pytest.raises(ValueError, match=r"pair.*prefixItems\[1\]"):
        pydantic_to_json_schema(TupleMapping)
