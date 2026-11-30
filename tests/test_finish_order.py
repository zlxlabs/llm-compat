from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from pytest_httpx import HTTPXMock

from llm_compat import ContentPolicyError, LLMClient
from llm_compat._collector import CollectorClient

MESSAGES = [{"role": "user", "content": "SECRET_PROMPT"}]


def _refusal_response(content: str = "I cannot help") -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "model": "deepseek-v4",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "content_filter",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _success_response(content: str = "ok") -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "model": "gpt-4o",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class _RecordingCollectorHttp:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def post(self, url: str, json: dict[str, Any] | None = None) -> httpx.Response:
        self.events.append("collector")
        return httpx.Response(201, request=httpx.Request("POST", url))


class _GatedCollectorHttp(_RecordingCollectorHttp):
    def __init__(self, events: list[str]) -> None:
        super().__init__(events)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def post(self, url: str, json: dict[str, Any] | None = None) -> httpx.Response:
        self.events.append("collector")
        self.started.set()
        await self.release.wait()
        return httpx.Response(201, request=httpx.Request("POST", url))


def _attach_collector(client: LLMClient, collector_http: Any) -> None:
    client._collector = CollectorClient(url="http://collector.test", http=collector_http)


@pytest.mark.asyncio
async def test_on_error_runs_before_cancellable_refusal_report(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(json=_refusal_response())
    httpx_mock.add_response(json=_refusal_response())
    events: list[str] = []
    collector_http = _GatedCollectorHttp(events)
    callback_calls: list[tuple[str, Exception]] = []

    def on_error(model: str, error: Exception) -> None:
        events.append("on_error")
        callback_calls.append((model, error))

    async with LLMClient(
        base_url="http://test/v1",
        api_key="sk-test",
        content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
        on_error=on_error,
    ) as client:
        _attach_collector(client, collector_http)
        task = asyncio.create_task(client.chat("deepseek-v4", MESSAGES))
        await asyncio.wait_for(collector_http.started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert events == ["on_error", "collector"]
    assert len(callback_calls) == 1
    assert callback_calls[0][0] == "deepseek-v4"
    assert isinstance(callback_calls[0][1], ContentPolicyError)


@pytest.mark.asyncio
async def test_on_error_hook_exception_does_not_skip_refusal_reports(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(json=_refusal_response())
    httpx_mock.add_response(json=_refusal_response())
    events: list[str] = []

    def on_error(model: str, error: Exception) -> None:
        events.append("on_error")
        raise RuntimeError("hook failure")

    async with LLMClient(
        base_url="http://test/v1",
        api_key="sk-test",
        content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
        on_error=on_error,
    ) as client:
        _attach_collector(client, _RecordingCollectorHttp(events))
        with pytest.raises(ContentPolicyError):
            await client.chat("deepseek-v4", MESSAGES)

    assert events == ["on_error", "collector", "collector"]


@pytest.mark.asyncio
async def test_on_success_hook_exception_does_not_skip_refusal_report(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(json=_refusal_response())
    httpx_mock.add_response(json=_success_response("fallback"))
    events: list[str] = []

    def on_success(model: str, latency_ms: int) -> None:
        events.append("on_success")
        raise RuntimeError("hook failure")

    async with LLMClient(
        base_url="http://test/v1",
        api_key="sk-test",
        content_fallbacks={"deepseek-*": ["gpt-4o"]},
        on_success=on_success,
    ) as client:
        _attach_collector(client, _RecordingCollectorHttp(events))
        result = await client.chat("deepseek-v4", MESSAGES)

    assert result.content == "fallback"
    assert events == ["on_success", "collector"]
