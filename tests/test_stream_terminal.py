from __future__ import annotations

import asyncio
from contextlib import suppress

import httpx
import pytest
from pytest_httpx import HTTPXMock

from llm_compat import ChatStream, IncompleteStreamError, LLMClient


async def _collect_stream(client: LLMClient, **extra: object) -> tuple[list[str], ChatStream]:
    stream = client.chat_stream(
        "gpt-4o",
        [{"role": "user", "content": "hi"}],
        **extra,
    )
    chunks = [chunk async for chunk in stream]
    return chunks, stream


def _stream_response(sse: bytes, httpx_mock: HTTPXMock) -> None:
    httpx_mock.add_response(
        stream=httpx.ByteStream(sse),
        headers={"content-type": "text/event-stream"},
    )


@pytest.mark.asyncio
async def test_stream_skips_non_object_sse_json_then_yields_later_chunk(
    httpx_mock: HTTPXMock,
) -> None:
    _stream_response(
        b"data: null\n\n"
        b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n",
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        chunks, stream = await _collect_stream(client)

    assert chunks == ["ok"]
    assert stream.finish_reason == "stop"


@pytest.mark.asyncio
async def test_stream_accepts_sse_data_line_without_space(httpx_mock: HTTPXMock) -> None:
    _stream_response(
        b'data:{"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        b"data:[DONE]\n\n",
        httpx_mock,
    )
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        chunks, stream = await _collect_stream(client)

    assert chunks == ["ok"]
    assert stream.finish_reason == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"n": 2},
        {"n": 2.0},
        {"extra_body": {"n": 2}},
        {"extra_body": {"n": 2.0}},
    ],
)
async def test_chat_stream_rejects_n_greater_than_one_before_request(
    httpx_mock: HTTPXMock,
    extra: dict[str, object],
) -> None:
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        with pytest.raises(ValueError, match="stream_n_unsupported"):
            client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}], **extra)
        # bool 是 int 子类，但不得按 n>1 拒绝。
        client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}], n=True)

    assert httpx_mock.get_requests() == []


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


@pytest.mark.asyncio
async def test_inline_break_releases_connection_without_aclose() -> None:
    """旧写法 async for + break 后连接必须释放（review R1-C P1 引用环回归锁）。"""
    client_disconnected = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = int(
            next(
                field.split(b":", 1)[1]
                for field in head.lower().split(b"\r\n")
                if field.startswith(b"content-length:")
            )
        )
        await reader.readexactly(length)
        # 上游持续生成：只发首个 SSE 块，声明大 Content-Length 后持住连接。
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Content-Length: 100000\r\n"
            b"\r\n"
            b'data: {"choices":[{"delta":{"content":"prefix"},'
            b'"finish_reason":null}]}\n\n'
        )
        await writer.drain()
        with suppress(ConnectionResetError, BrokenPipeError):
            await reader.read()  # 客户端断开时返回 b""，异常重置时抛错
        writer.close()
        client_disconnected.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with LLMClient(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-test",
            timeout=5.0,
            max_retries=0,
        ) as client:
            # 内联创建流对象：循环退出后调用方不保留任何引用。
            async for chunk in client.chat_stream(
                "gpt-4o", [{"role": "user", "content": "hi"}]
            ):
                assert chunk == "prefix"
                break
            # 不调 aclose、不触发 gc：asyncio 的 asyncgen finalizer 在引用
            # 计数归零后调度 aclose 任务，只需让事件循环跑若干拍让它完成。
            for _ in range(50):
                await asyncio.sleep(0)
            assert client_disconnected.is_set(), (
                "break 后连接未被服务端观测为关闭"
            )
    finally:
        server.close()
