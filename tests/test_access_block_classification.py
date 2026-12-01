"""Regression tests for #71 (F07) — 403 access blocks are not content refusals.

Contract: an HTTP 403 whose body carries only generic wording such as
``blocked`` (e.g. an IP-allowlist gateway rejection) is an
authentication/access failure. It must surface directly (``FatalError`` with
``permission_denied``) without sending any request to the fallback model.
A 403 carrying an explicit content-policy signal still walks the content
fallback chain (control case).
"""
from __future__ import annotations

import json

import pytest
from pytest_httpx import HTTPXMock

from llm_compat.client import LLMClient
from llm_compat.errors import ContentPolicyError, FatalError
from llm_compat.sync import SyncLLMClient

MESSAGES = [{"role": "user", "content": "hello"}]


def _chat_response(content: str) -> dict:
    return {
        "id": "chatcmpl-71",
        "object": "chat.completion",
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _access_block_body() -> dict:
    return {
        "error": {
            "code": "ip_not_allowed",
            "message": "Request blocked by IP allowlist",
            "type": "access_denied",
        }
    }


class TestAccessBlockClassification:
    async def test_403_ip_allowlist_raises_without_fallback(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(status_code=403, json=_access_block_body())
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4o"]},
            max_retries=0,
        ) as client:
            with pytest.raises(FatalError) as exc_info:
                await client.chat("deepseek-v4", MESSAGES)
            assert not isinstance(exc_info.value, ContentPolicyError)
            assert exc_info.value.error_kind == "permission_denied"
            assert exc_info.value.http_status == 403
            assert exc_info.value.trace is not None
            assert exc_info.value.trace.final_outcome == "permission_denied"
            assert client.stats.success_count == 0
            assert client.stats.fallback_count == 0
        assert [
            json.loads(request.content)["model"]
            for request in httpx_mock.get_requests(method="POST")
        ] == ["deepseek-v4"]

    def test_403_ip_allowlist_raises_without_fallback_sync(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(status_code=403, json=_access_block_body())
        with SyncLLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4o"]},
            max_retries=0,
        ) as client:
            with pytest.raises(FatalError) as exc_info:
                client.chat("deepseek-v4", MESSAGES)
            assert exc_info.value.error_kind == "permission_denied"
            assert client.stats.fallback_count == 0
        assert [
            json.loads(request.content)["model"]
            for request in httpx_mock.get_requests(method="POST")
        ] == ["deepseek-v4"]

    async def test_403_with_content_policy_signal_still_falls_back(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            status_code=403,
            json={"error": {"message": "content policy violation"}},
        )
        httpx_mock.add_response(json=_chat_response("fallback answer"))
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4o"]},
            max_retries=0,
        ) as client:
            result = await client.chat("deepseek-v4", MESSAGES)
            assert result.content == "fallback answer"
            assert result.fallback_from == "deepseek-v4"
            assert client.stats.success_count == 1
        assert [
            json.loads(request.content)["model"]
            for request in httpx_mock.get_requests(method="POST")
        ] == ["deepseek-v4", "gpt-4o"]
