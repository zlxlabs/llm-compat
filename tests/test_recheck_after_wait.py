from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest

from llm_compat import LLMClient, RetryableError, retry
from llm_compat._keyword_cache import get_cache_version, get_cached_keywords

_Response = tuple[int, bytes, dict[str, str]]
_OK = b'{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}'
_SSE = (
    b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
    b"data: [DONE]\n\n"
)


@contextmanager
def _serve(respond: Callable[[str, str, dict[str, Any]], _Response]) -> Iterator[str]:
    """Run a loopback HTTP server and pass wire requests to the test handler.

    Args:
        respond: Handler receiving the HTTP method, path and decoded body.

    Yields:
        Base URL for the server's allocated port.
    """
    class Handler(BaseHTTPRequestHandler):
        def handle_request(self) -> None:
            """Read the actual request body and write the scripted response."""
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length)) if length else {}
            status, body, headers = respond(self.command, self.path, payload)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        # BaseHTTPRequestHandler dispatches these exact names from the HTTP method.
        do_GET = do_POST = handle_request  # noqa: N815

        def log_message(self, format: str, *args: Any) -> None:
            """Suppress the HTTP server's access logs during the tests."""

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def _messages(content: str) -> list[dict[str, Any]]:
    """Build a chat message whose content identifies it at the server.

    Args:
        content: Request identifier to place in the user message.

    Returns:
        The input messages for a chat call.
    """
    return [{"role": "user", "content": content}]


def test_late_cold_start_failure_keeps_successful_keywords() -> None:
    """A concurrent 503 cannot overwrite the word list already loaded by a 200."""
    first_arrived, second_arrived, release_failure = Event(), Event(), Event()
    get_number = itertools.count()

    def respond(method: str, path: str, payload: dict[str, Any]) -> _Response:
        """Wait for overlapping cache misses, then serve the 200 before the 503."""
        assert (method, path, payload) == ("GET", "/words", {})
        if next(get_number) == 0:
            first_arrived.set()
            assert second_arrived.wait(4)
            return 200, b"concurrent-keyword\n", {}
        second_arrived.set()
        assert release_failure.wait(4)
        return 503, b"", {}

    with _serve(respond) as base, ThreadPoolExecutor(max_workers=2) as pool:
        url = f"{base}/words"
        first = pool.submit(get_cached_keywords, url)
        assert first_arrived.wait(4)
        second = pool.submit(get_cached_keywords, url)
        try:
            assert first.result(4) == ["concurrent-keyword"]
            assert second_arrived.is_set() and not second.done()
            assert get_cache_version(url) == 1
        finally:
            release_failure.set()
        assert second.result(4) == ["concurrent-keyword"]
        assert get_cached_keywords(url) == ["concurrent-keyword"]
        assert get_cache_version(url) == 1


async def test_retry_expires_waiting_for_semaphore_and_never_posts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 429 retry that queues within budget must not post after the slot frees late."""
    loop = asyncio.get_running_loop()
    first_arrived, blocker_arrived, slot_waiting = (asyncio.Event() for _ in range(3))
    release_429, release_blocker = Event(), Event()
    received: list[str] = []
    budget = 1.0
    now = 100.0
    watchdog = 20.0
    # Leave the event loop and HTTP I/O on real time; only retry policy reads this clock.
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: now))

    def respond(method: str, path: str, payload: dict[str, Any]) -> _Response:
        """Record real POSTs and hold responses until the test releases each gate."""
        assert (method, path) == ("POST", "/chat/completions")
        who = payload["messages"][0]["content"]
        received.append(who)
        if len(received) == 1:
            assert who == "retrying"
            loop.call_soon_threadsafe(first_arrived.set)
            assert release_429.wait(watchdog)
            return 429, b"", {"Retry-After": "0"}
        if who == "blocker":
            loop.call_soon_threadsafe(blocker_arrived.set)
            assert release_blocker.wait(watchdog)
        return 200, _OK, {}

    with _serve(respond) as base:
        async with LLMClient(
            base, "dummy", max_concurrency=1, max_retries=1, total_timeout=budget,
            timeout=httpx.Timeout(watchdog),
        ) as client, asyncio.timeout(watchdog):
            sem = client._get_semaphore()
            assert sem is not None
            acquire = sem.acquire

            async def observe_acquire() -> Literal[True]:
                """Signal a contended acquire while leaving actual queuing to asyncio.

                Returns:
                    The result of acquiring the real semaphore.
                """
                if sem.locked():
                    # The observer cannot resume until acquire() has enqueued and suspended.
                    slot_waiting.set()
                return await acquire()

            monkeypatch.setattr(sem, "acquire", observe_acquire)
            retrying = asyncio.create_task(client.chat("gpt-4o", _messages("retrying")))
            tasks = [retrying]
            try:
                await first_arrived.wait()
                blocker = asyncio.create_task(client.chat("gpt-4o", _messages("blocker")))
                tasks.append(blocker)
                await slot_waiting.wait()  # The blocker queues behind the first POST.
                slot_waiting.clear()
                release_429.set()
                await blocker_arrived.wait()
                await slot_waiting.wait()  # The retry queues while the clock is still frozen.
                assert sem.locked() and not retrying.done()
                assert received == ["retrying", "blocker"]
                now += budget + 1.0
                release_blocker.set()
                assert (await blocker).content == "ok"
                with pytest.raises(RetryableError, match=r"^Total timeout .* exceeded") as error:
                    await retrying
                assert type(error.value) is RetryableError
                cause = error.value.__cause__
                assert isinstance(cause, httpx.HTTPStatusError)
                assert cause.response.status_code == 429
                assert received == ["retrying", "blocker"]
            finally:
                release_429.set()
                release_blocker.set()
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)


async def test_delayed_stream_uses_rebuilt_http_client_on_first_iteration() -> None:
    """A stream constructed before close works when first consumed after rebuild."""
    posts: list[tuple[str, bool]] = []

    def respond(method: str, path: str, payload: dict[str, Any]) -> _Response:
        """Record content and stream flags from the requests sent over HTTP."""
        assert (method, path) == ("POST", "/chat/completions")
        stream = payload.get("stream", False)
        posts.append((payload["messages"][0]["content"], stream))
        if stream:
            return 200, _SSE, {"Content-Type": "text/event-stream"}
        return 200, _OK, {}

    with _serve(respond) as base:
        async with LLMClient(base, "dummy") as client:
            old = client._get_http()
            delayed = client.chat_stream("gpt-4o", _messages("delayed"))
            assert posts == []
            await client.close()
            assert old.is_closed
            assert (await client.chat("gpt-4o", _messages("rebuild"))).content == "ok"
            assert client._get_http() is not old
            assert posts == [("rebuild", False)]
            assert [chunk async for chunk in delayed] == ["ok"]
            assert delayed.finish_reason == "stop"
            assert posts == [("rebuild", False), ("delayed", True)]
