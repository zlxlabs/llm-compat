"""Regression tests for #71 (F04) — empty text results must not count as success.

Contract: a plain-text ``chat()`` (sync and async) whose upstream returns
HTTP 200 / ``finish_reason='stop'`` with ``message.content`` of ``None`` or
``""`` and no ``tool_calls`` delivers nothing. It must raise, must not record
success, must not fire the success hook, and must carry a non-success trace.
Only strictly empty content is rejected — whitespace is still deliverable.
``chat_json`` and tool-call semantics are unchanged.
"""
from __future__ import annotations

import json

import pytest
from pytest_httpx import HTTPXMock

from llm_compat.client import LLMClient
from llm_compat.errors import ContentPolicyError, JSONParseError, LLMCallError
from llm_compat.sync import SyncLLMClient

MESSAGES = [{"role": "user", "content": "summarize this"}]


def _text_response(content: object, *, finish_reason: str = "stop") -> dict:
    return {
        "id": "chatcmpl-71",
        "object": "chat.completion",
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 0, "total_tokens": 10},
    }


def _tracked_client_hooks() -> tuple[list, list, dict]:
    successes: list = []
    errors: list = []
    kwargs = {
        "on_success": lambda model, latency_ms: successes.append((model, latency_ms)),
        "on_error": lambda model, error: errors.append((model, error)),
    }
    return successes, errors, kwargs


class TestAsyncEmptyContent:
    @pytest.mark.parametrize("upstream", [None, ""], ids=["null", "empty-string"])
    async def test_empty_text_raises_without_success_accounting(
        self, httpx_mock: HTTPXMock, upstream: object
    ) -> None:
        httpx_mock.add_response(json=_text_response(upstream))
        successes, errors, hooks = _tracked_client_hooks()
        async with LLMClient(
            base_url="http://test/v1", api_key="secret", **hooks
        ) as client:
            with pytest.raises(LLMCallError) as exc_info:
                await client.chat("gpt-4o", MESSAGES)
            assert not isinstance(exc_info.value, ContentPolicyError)
            assert client.stats.success_count == 0
            assert client.stats.error_count == 1
            assert successes == []
            assert len(errors) == 1
            assert exc_info.value.trace is not None
            assert exc_info.value.trace.final_outcome == "malformed_response"

    async def test_non_empty_text_still_succeeds(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json=_text_response("actual summary"))
        successes, errors, hooks = _tracked_client_hooks()
        async with LLMClient(
            base_url="http://test/v1", api_key="secret", **hooks
        ) as client:
            result = await client.chat("gpt-4o", MESSAGES)
            assert result.content == "actual summary"
            assert result.trace is not None
            assert result.trace.final_outcome == "success"
            assert client.stats.success_count == 1
            assert len(successes) == 1
            assert errors == []

    async def test_whitespace_only_text_is_deliverable(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json=_text_response("   "))
        async with LLMClient(base_url="http://test/v1", api_key="secret") as client:
            result = await client.chat("gpt-4o", MESSAGES)
            assert result.content == "   "
            assert client.stats.success_count == 1

    async def test_tool_calls_with_empty_content_keep_tools_semantics(
        self, httpx_mock: HTTPXMock
    ) -> None:
        payload = _text_response("")
        payload["choices"][0]["message"]["tool_calls"] = [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": "{}"},
            }
        ]
        httpx_mock.add_response(json=payload)
        async with LLMClient(
            base_url="http://test/v1",
            api_key="secret",
            content_fallbacks={"gpt-*": ["gpt-4o-mini"]},
        ) as client:
            result = await client.chat("gpt-4o", MESSAGES)
            assert result.content == ""
            assert client.stats.success_count == 1
            assert client.stats.fallback_count == 0

    async def test_chat_json_empty_content_still_json_parse_error(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json=_text_response(""))
        async with LLMClient(
            base_url="http://test/v1",
            api_key="secret",
            content_fallbacks={"gpt-*": ["gpt-4o-mini"]},
        ) as client:
            with pytest.raises(JSONParseError):
                await client.chat_json("gpt-4o", MESSAGES)
            assert client.stats.success_count == 0
            assert client.stats.fallback_count == 0

    @pytest.mark.parametrize("upstream", [None, ""], ids=["null", "empty-string"])
    async def test_empty_text_with_fallback_chain_walks_fallback(
        self, httpx_mock: HTTPXMock, upstream: object
    ) -> None:
        httpx_mock.add_response(json=_text_response(upstream))
        httpx_mock.add_response(json=_text_response("fallback summary"), is_optional=True)
        successes, errors, hooks = _tracked_client_hooks()
        async with LLMClient(
            base_url="http://test/v1",
            api_key="secret",
            content_fallbacks={"gpt-*": ["gpt-4o-mini"]},
            **hooks,
        ) as client:
            result = await client.chat("gpt-4o", MESSAGES)
            assert result.content == "fallback summary"
            assert result.model == "gpt-4o-mini"
            assert result.fallback_from == "gpt-4o"
            assert result.trace is not None
            assert result.trace.final_outcome == "success"
            assert result.trace.model_attempts[0].detection_layer == "malformed"
            assert client.stats.success_count == 1
            assert client.stats.error_count == 0
            assert client.stats.fallback_count == 1
            assert len(successes) == 1
            assert errors == []
        assert [
            json.loads(request.content)["model"]
            for request in httpx_mock.get_requests(method="POST")
        ] == ["gpt-4o", "gpt-4o-mini"]


class TestSyncEmptyContent:
    @pytest.mark.parametrize("upstream", [None, ""], ids=["null", "empty-string"])
    def test_empty_text_raises_without_success_accounting(
        self, httpx_mock: HTTPXMock, upstream: object
    ) -> None:
        httpx_mock.add_response(json=_text_response(upstream))
        successes, errors, hooks = _tracked_client_hooks()
        with SyncLLMClient(
            base_url="http://test/v1", api_key="secret", **hooks
        ) as client:
            with pytest.raises(LLMCallError) as exc_info:
                client.chat("gpt-4o", MESSAGES)
            assert not isinstance(exc_info.value, ContentPolicyError)
            assert client.stats.success_count == 0
            assert client.stats.error_count == 1
            assert successes == []
            assert len(errors) == 1
            assert exc_info.value.trace is not None
            assert exc_info.value.trace.final_outcome == "malformed_response"

    def test_non_empty_text_still_succeeds(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_text_response("actual summary"))
        successes, errors, hooks = _tracked_client_hooks()
        with SyncLLMClient(
            base_url="http://test/v1", api_key="secret", **hooks
        ) as client:
            result = client.chat("gpt-4o", MESSAGES)
            assert result.content == "actual summary"
            assert client.stats.success_count == 1
            assert len(successes) == 1
            assert errors == []

    @pytest.mark.parametrize("upstream", [None, ""], ids=["null", "empty-string"])
    def test_empty_text_with_fallback_chain_walks_fallback(
        self, httpx_mock: HTTPXMock, upstream: object
    ) -> None:
        httpx_mock.add_response(json=_text_response(upstream))
        httpx_mock.add_response(json=_text_response("fallback summary"), is_optional=True)
        successes, errors, hooks = _tracked_client_hooks()
        with SyncLLMClient(
            base_url="http://test/v1",
            api_key="secret",
            content_fallbacks={"gpt-*": ["gpt-4o-mini"]},
            **hooks,
        ) as client:
            result = client.chat("gpt-4o", MESSAGES)
            assert result.content == "fallback summary"
            assert result.model == "gpt-4o-mini"
            assert result.fallback_from == "gpt-4o"
            assert result.trace is not None
            assert result.trace.final_outcome == "success"
            assert result.trace.model_attempts[0].detection_layer == "malformed"
            assert client.stats.success_count == 1
            assert client.stats.error_count == 0
            assert client.stats.fallback_count == 1
            assert len(successes) == 1
            assert errors == []
        assert [
            json.loads(request.content)["model"]
            for request in httpx_mock.get_requests(method="POST")
        ] == ["gpt-4o", "gpt-4o-mini"]
