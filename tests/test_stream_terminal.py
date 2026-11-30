from __future__ import annotations

import httpx
import pytest
from pytest_httpx import HTTPXMock

from llm_compat import ChatStream, IncompleteStreamError, LLMClient


def _stream_response(sse: bytes, httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        stream=httpx.ByteStream(sse),
        headers={"content-type": "text/event-stream"},
    )


@pytest.mark.asyncio
async def test_stream_exposes_finish_reason_and_skips_usage_chunks(
    httpx_mock: HTTPXMock,
) -> None:
    _stream_response(
        b'data: {"choices":[{"delta":{"content":"hel"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[],"usage":{"completion_tokens":2}}\n\n'
        b'data: {"choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n",
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        assert isinstance(stream, ChatStream)
        chunks = [chunk async for chunk in stream]

    assert chunks == ["hel", "lo"]
    assert stream.finish_reason == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "content_filter"])
async def test_non_stop_finish_reasons_are_exposed_without_error(
    httpx_mock: HTTPXMock,
    finish_reason: str,
) -> None:
    _stream_response(
        (
            'data: {"choices":[{"delta":{"content":"prefix"},'
            f'"finish_reason":"{finish_reason}"}}]}}\n\n'
            "data: [DONE]\n\n"
        ).encode(),
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        chunks = [chunk async for chunk in stream]

    assert chunks == ["prefix"]
    assert stream.finish_reason == finish_reason


@pytest.mark.asyncio
async def test_finish_reason_allows_eof_without_done(httpx_mock: HTTPXMock) -> None:
    _stream_response(
        b'data: {"choices":[{"delta":{"content":"complete"},"finish_reason":"stop"}]}\n\n',
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        chunks = [chunk async for chunk in stream]

    assert chunks == ["complete"]
    assert stream.finish_reason == "stop"


@pytest.mark.asyncio
async def test_stream_keeps_last_nonempty_finish_reason(httpx_mock: HTTPXMock) -> None:
    _stream_response(
        b'data: {"choices":[{"delta":{"content":"first"},"finish_reason":"length"}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"second"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"content_filter"}]}\n\n'
        b"data: [DONE]\n\n",
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        chunks = [chunk async for chunk in stream]

    assert chunks == ["first", "second"]
    assert stream.finish_reason == "content_filter"


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [b"data: [DONE]\n\n", b""])
async def test_stream_without_finish_reason_yields_prefix_then_raises(
    httpx_mock: HTTPXMock,
    terminal: bytes,
) -> None:
    _stream_response(
        b'data: {"choices":[{"delta":{"content":"prefix"},"finish_reason":null}]}\n\n'
        + terminal,
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        chunks: list[str] = []
        with pytest.raises(IncompleteStreamError):
            async for chunk in stream:
                chunks.append(chunk)

    assert chunks == ["prefix"]
    assert stream.finish_reason is None


@pytest.mark.asyncio
async def test_early_break_and_aclose_do_not_check_stream_terminal(
    httpx_mock: HTTPXMock,
) -> None:
    _stream_response(
        b'data: {"choices":[{"delta":{"content":"prefix"},"finish_reason":null}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"suffix"},"finish_reason":"stop"}]}\n\n',
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        chunks: list[str] = []
        async for chunk in stream:
            chunks.append(chunk)
            break
        await stream.aclose()

    assert chunks == ["prefix"]
    assert stream.finish_reason is None
