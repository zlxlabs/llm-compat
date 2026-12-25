from __future__ import annotations

import pytest
from pytest_httpx import HTTPXMock

from llm_compat._types import TokenUsage
from llm_compat.client import LLMClient
from llm_compat.errors import LLMCallError
from llm_compat.sync import SyncLLMClient

MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.mark.parametrize("payload", [[], {}, {"choices": None}, {"choices": []},
                                     {"choices": [None]}, {"choices": [{}]},
                                     {"choices": [{"message": None}]}])
@pytest.mark.parametrize("json_mode", [False, True])
@pytest.mark.parametrize("sync", [False, True])
async def test_malformed_envelope(httpx_mock: HTTPXMock, payload: object,
                                  json_mode: bool, sync: bool) -> None:
    httpx_mock.add_response(json=payload)
    successes: list = []
    kwargs = dict(base_url="http://test/v1", api_key="secret",
                  on_success=lambda *args: successes.append(args))
    if sync:
        with SyncLLMClient(**kwargs) as client:
            with pytest.raises(LLMCallError) as exc:
                (client.chat_json if json_mode else client.chat)("gpt-4o", MESSAGES)
            assert client.stats.error_count == 1 and client.stats.success_count == 0
    else:
        async with LLMClient(**kwargs) as client:
            with pytest.raises(LLMCallError) as exc:
                await (client.chat_json if json_mode else client.chat)("gpt-4o", MESSAGES)
            assert client.stats.error_count == 1 and client.stats.success_count == 0
    assert exc.value.error_kind == "malformed_response"
    assert exc.value.trace is not None
    assert exc.value.trace.final_outcome == "malformed_response"
    assert not successes


@pytest.mark.parametrize("usage,expected", [
    (None, None), ({}, None), ("invalid", None),
    ({"prompt_tokens": None, "completion_tokens": None, "total_tokens": None}, None),
    ({"prompt_tokens": True}, None),
    ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, TokenUsage(0, 0, 0, 0)),
    ({"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": None},
     TokenUsage(10, 20, 0, 0)),
    ({"completion_tokens_details": {"reasoning_tokens": 5}}, TokenUsage(0, 0, 0, 5)),
])
@pytest.mark.parametrize("omit", [False, True])
@pytest.mark.parametrize("sync", [False, True])
async def test_usage_boundary(httpx_mock: HTTPXMock, usage: object, expected: object,
                              omit: bool, sync: bool) -> None:
    payload = {"choices": [{"message": {"content": '{"ok": true}'}}]}
    if not omit:
        payload["usage"] = usage
    httpx_mock.add_response(json=payload)
    kwargs = dict(base_url="http://test/v1", api_key="secret")
    if sync:
        with SyncLLMClient(**kwargs) as client:
            result = client.chat("gpt-4o", MESSAGES)
            assert client.stats.total_calls == 1
            assert client.stats.success_count == 1 and client.stats.error_count == 0
    else:
        async with LLMClient(**kwargs) as client:
            result = await client.chat("gpt-4o", MESSAGES)
            assert client.stats.total_calls == 1
            assert client.stats.success_count == 1 and client.stats.error_count == 0
    assert result.usage == (None if omit else expected)
