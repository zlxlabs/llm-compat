from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Literal

import httpx
import pytest

from llm_compat import ChatStream, LLMClient

_Tail = Literal["heartbeat", "done", "eof", "silence", "buffered", "cancel-race"]
_DEADLINE_LOG = "SSE stream post-terminal deadline exceeded; closing response"


@asynccontextmanager
async def _sse_server(
    tail: _Tail, *, terminal_delay: float = 0.0,
) -> AsyncIterator[tuple[int, asyncio.Event]]:
    disconnected = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def send(data: bytes) -> None:
            writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            await writer.drain()

        try:
            head = await reader.readuntil(b"\r\n\r\n")
            assert head.startswith(b"POST /v1/chat/completions HTTP/1.1\r\n")
            length = int(next(
                field.split(b":", 1)[1]
                for field in head.lower().split(b"\r\n")
                if field.startswith(b"content-length:")
            ))
            assert json.loads(await reader.readexactly(length))["stream"] is True
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )
            if tail in ("buffered", "cancel-race"):
                body = (
                    b'data: {"choices":[{"delta":{"content":"first"},'
                    b'"finish_reason":"length"}]}\n\n'
                    b'data: {"choices":[{"delta":{"content":"second"},"finish_reason":null}]}\n\n'
                )
                if tail == "buffered":
                    body += (
                        b'data: {"choices":[{"finish_reason":"content_filter"}]}\n\n'
                        b"data: [DONE]\n\n"
                    )
                await send(body)
            else:
                await send(b'data: {"choices":[{"delta":{"content":"complete"}}]}\n\n')
                if tail != "silence":
                    if terminal_delay:
                        await asyncio.sleep(terminal_delay)
                    await send(b'data: {"choices":[{"finish_reason":"stop"}]}\n\n')
            if tail == "eof":
                writer.write(b"0\r\n\r\n")
                await writer.drain()
                return
            if tail == "done":
                await send(b'data: {"choices":[],"usage":{"completion_tokens":1}}\n\n')
                await send(b"data: [DONE]\n\n")
            if tail == "heartbeat":
                # Do not terminate the HTTP body; only the client can end this exchange.
                pings = 0
                # A ping racing with client closure can turn TCP EOF into a reset.
                with suppress(ConnectionResetError, BrokenPipeError):
                    # 0.02s 为服务端发送 : ping 保活注释的间隔（远短于客户端读超时）；
                    # 客户端断开后 reader.read(1) 返回 EOF(b"") 退出并触发外层 disconnected。
                    while True:
                        try:
                            peer_byte = await asyncio.wait_for(reader.read(1), timeout=0.02)
                        except asyncio.TimeoutError:  # noqa: UP041 (distinct on Python 3.10)
                            await send(b": ping\n\n")
                            pings += 1
                            continue
                        assert peer_byte == b""
                        break
                assert pings >= 2
            else:
                assert await reader.read() == b""
            disconnected.set()
        finally:
            writer.close()
            with suppress(ConnectionResetError, BrokenPipeError):
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)

    handlers: list[asyncio.Task[None]] = []
    server = await asyncio.start_server(
        lambda reader, writer: handlers.append(asyncio.create_task(handle(reader, writer))),
        "127.0.0.1", 0,
    )
    try:
        yield server.sockets[0].getsockname()[1], disconnected
        await asyncio.wait_for(asyncio.gather(*handlers), timeout=2.0)
    finally:
        server.close()
        for handler in handlers:
            if not handler.done():
                handler.cancel()
        await asyncio.wait_for(asyncio.gather(*handlers, return_exceptions=True), timeout=2.0)
        await asyncio.wait_for(server.wait_closed(), timeout=1.0)


@pytest.mark.parametrize(
    "use_total_budget", [False, True], ids=["default-grace", "remaining-budget"],
)
async def test_post_terminal_heartbeats_cannot_extend_deadline(
    use_total_budget: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    options = {"total_timeout": 0.8} if use_total_budget else {}
    # Spend 450 ms before the terminal event: restarting the 800 ms budget at
    # finish_reason would trip the 1.1 s watchdog, even with the 1 s grace cap.
    async with (
        _sse_server(
            "heartbeat", terminal_delay=0.45 if use_total_budget else 0.0,
        ) as (port, disconnected),
        LLMClient(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-test",
            timeout=httpx.Timeout(0.65),
            **options,
        ) as client,
    ):
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        async def collect() -> list[str]:
            return [chunk async for chunk in stream]

        assert await asyncio.wait_for(collect(), timeout=1.1 if use_total_budget else 2.5) == [
            "complete",
        ]
        assert stream.finish_reason == "stop"
        # Observe TCP closure while the HTTP client and ChatStream are still held.
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)

    assert caplog.record_tuples.count(("llm_compat.client", logging.WARNING, _DEADLINE_LOG)) == 1


async def test_slow_consumer_keeps_buffered_post_terminal_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with (
        _sse_server("buffered") as (port, disconnected),
        LLMClient(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-test",
            timeout=httpx.Timeout(2.0),
        ) as client,
    ):
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        chunks = [await anext(stream)]
        assert chunks == ["first"]
        assert stream.finish_reason == "length"
        await asyncio.sleep(1.2)
        chunks.extend([chunk async for chunk in stream])
        assert chunks == ["first", "second"]
        assert stream.finish_reason == "content_filter"
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)

    assert _DEADLINE_LOG not in caplog.messages


async def test_post_terminal_cancel_racing_buffered_read_propagates() -> None:
    async with (
        _sse_server("cancel-race") as (port, disconnected),
        LLMClient(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-test",
            timeout=httpx.Timeout(2.0),
        ) as client,
    ):
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        assert await anext(stream) == "first"
        assert stream.finish_reason == "length"

        async def collect() -> list[str]:
            return [chunk async for chunk in stream]

        consumer = asyncio.create_task(collect())
        # Let the old wait_for implementation's buffered read finish in its
        # child task, then cancel before the consumer can resume on Python 3.11.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        # The client and stream are still held: cancellation must close the socket.
        await asyncio.wait_for(disconnected.wait(), timeout=1.0)


@pytest.mark.parametrize("tail", ["done", "eof", "silence"])
async def test_stream_terminal_controls_over_http(
    tail: _Tail, caplog: pytest.LogCaptureFixture,
) -> None:
    options = {"total_timeout": 0.05} if tail == "silence" else {}
    async with (
        _sse_server(tail) as (port, _),
        LLMClient(
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="sk-test",
            timeout=httpx.Timeout(read=0.2, connect=2.0, write=2.0, pool=2.0),
            **options,
        ) as client,
    ):
        stream = client.chat_stream("gpt-4o", [{"role": "user", "content": "hi"}])
        async def check_stream() -> None:
            assert await anext(stream) == "complete"
            if tail == "silence":
                with pytest.raises(httpx.ReadTimeout):
                    await anext(stream)
                assert stream.finish_reason is None
            else:
                assert [chunk async for chunk in stream] == []
                assert stream.finish_reason == "stop"

        await asyncio.wait_for(check_stream(), timeout=2.5)
    assert _DEADLINE_LOG not in caplog.messages


@pytest.mark.parametrize("use_factory", [True, False], ids=["factory", "initializer"])
async def test_stream_construction_accepts_legacy_arguments(use_factory: bool) -> None:
    async with httpx.AsyncClient() as http:
        def get_http() -> httpx.AsyncClient:
            return http

        if use_factory:
            stream = ChatStream._from_http_factory(get_http, {})
        else:
            stream = ChatStream.__new__(ChatStream)
            stream._initialize(get_http, {})
        assert stream.finish_reason is None
        await stream.aclose()


async def test_post_terminal_read_timeout_error_propagates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    read_error = asyncio.TimeoutError("upstream read failed")  # noqa: UP041 (Python 3.10)

    class FailingBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield (
                b'data: {"choices":[{"delta":{"content":"complete"},"finish_reason":"stop"}]}\n\n'
            )
            raise read_error

    transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=FailingBody()))
    async with httpx.AsyncClient(base_url="http://test/v1", transport=transport) as http:
        stream = ChatStream(http, {})
        assert await anext(stream) == "complete"
        assert stream.finish_reason == "stop"
        with pytest.raises(asyncio.TimeoutError) as caught:
            await anext(stream)
        assert caught.value is read_error
    assert _DEADLINE_LOG not in caplog.messages


async def test_chat_stream_rejects_n_greater_than_one_before_request() -> None:
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        with pytest.raises(ValueError, match="stream_n_unsupported"):
            client.chat_stream(
                "gpt-4o",
                [{"role": "user", "content": "hi"}],
                n=2,
            )
        with pytest.raises(ValueError, match="stream_n_unsupported"):
            client.chat_stream(
                "gpt-4o",
                [{"role": "user", "content": "hi"}],
                extra_body={"n": 2},
            )


async def test_chat_stream_rejects_float_n_greater_than_one_before_request() -> None:
    async with LLMClient(base_url="http://test/v1", api_key="sk-test") as client:
        with pytest.raises(ValueError, match="stream_n_unsupported"):
            client.chat_stream(
                "gpt-4o",
                [{"role": "user", "content": "hi"}],
                n=2.0,
            )
        with pytest.raises(ValueError, match="stream_n_unsupported"):
            client.chat_stream(
                "gpt-4o",
                [{"role": "user", "content": "hi"}],
                extra_body={"n": 2.0},
            )
