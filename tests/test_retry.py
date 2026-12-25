"""Tests for llm_compat.retry — smart retry with error classification."""
from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from llm_compat import retry
from llm_compat.errors import FatalError, RetryableError, TimeoutError, TruncationError
from llm_compat.retry import async_retry_call, sync_retry_call


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("header", ["-1", "nan", "inf", "-inf", "0"])
@pytest.mark.parametrize("budget", [0.5, 2.0])
async def test_invalid_retry_after_backoff(
    monkeypatch: pytest.MonkeyPatch, mode: str, status: int, header: str, budget: float,
) -> None:
    sleeps: list[float] = []
    calls = 0
    monkeypatch.setattr(retry.random, "random", lambda: 0.5)
    monkeypatch.setattr(retry.time, "sleep", sleeps.append)

    async def async_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(retry.asyncio, "sleep", async_sleep)

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status, headers={"Retry-After": header})
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handle)

    async def run() -> str:
        if mode == "sync":
            with httpx.Client(transport=transport) as client:
                return sync_retry_call(
                    lambda: client.post("http://test").raise_for_status().text,
                    base_delay=1, total_timeout=budget,
                )
        async with httpx.AsyncClient(transport=transport) as client:
            async def post() -> str:
                return (await client.post("http://test")).raise_for_status().text

            return await async_retry_call(post, base_delay=1, total_timeout=budget)

    if budget < 1 and header != "0":
        with pytest.raises(RetryableError, match="Total timeout"):
            await run()
        assert calls == 1
        assert sleeps == []
    else:
        assert await run() == "ok"
        assert calls == 2
        assert sleeps == [0 if header == "0" else 1]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "retry_after,request_time,sleep_lag,expected_sleeps,expected_requests,always_fail",
    [
        pytest.param("2", 0.0, 0.0, [], [0.0], False, id="past-deadline"),
        pytest.param(None, 0.0, 0.0, [], [0.0], False, id="backoff-past-deadline"),
        pytest.param("0.1", 0.25, 0.0, [], [0.0], False, id="request-used-budget"),
        pytest.param("0.1", 0.0, 0.0, [0.1], [0.0, 0.1], False, id="before-deadline"),
        pytest.param("0.125", 0.125, 0.0, [], [0.0], False, id="equal-to-remaining"),
        pytest.param("0.1", 0.0, 0.2, [0.1], [0.0], False, id="late-wake"),
        # The fourth backoff would put the next request at 0.46875s, past 0.25s.
        pytest.param(
            None, 0.0, 0.0, [0.03125, 0.0625, 0.125], [0.0, 0.03125, 0.09375, 0.21875],
            True, id="cumulative-backoff",
        ),
    ],
)
async def test_retry_deadline(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    retry_after: str | None,
    request_time: float,
    sleep_lag: float,
    expected_sleeps: list[float],
    expected_requests: list[float],
    always_fail: bool,
) -> None:
    total_timeout = 0.25
    base_delay = 0.03125 if always_fail else 1.0
    now = 0.0
    sleeps: list[float] = []
    requests: list[float] = []

    def sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay + sleep_lag

    async def async_sleep(delay: float) -> None:
        sleep(delay)

    # Patch only the retry module's clock and sleep, not the event loop's clock.
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(retry, "asyncio", SimpleNamespace(sleep=async_sleep))
    monkeypatch.setattr(retry, "random", SimpleNamespace(random=lambda: 0.5))

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal now
        assert request.method == "POST"
        requests.append(now)
        if always_fail:
            return httpx.Response(503)
        if len(requests) == 1:
            now += request_time
            headers = {"Retry-After": retry_after} if retry_after is not None else {}
            return httpx.Response(429, headers=headers)
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handle)

    async def run() -> str:
        if mode == "sync":
            with httpx.Client(transport=transport) as client:
                return sync_retry_call(
                    lambda: client.post("http://test/chat").raise_for_status().text,
                    max_retries=100, base_delay=base_delay, total_timeout=total_timeout,
                )
        async with httpx.AsyncClient(transport=transport) as client:
            async def post() -> str:
                return (await client.post("http://test/chat")).raise_for_status().text

            return await async_retry_call(
                post, max_retries=100, base_delay=base_delay, total_timeout=total_timeout,
            )

    if always_fail or len(expected_requests) == 1:
        with pytest.raises(RetryableError) as exc_info:
            await run()
        assert type(exc_info.value) is RetryableError
        cause = exc_info.value.__cause__
        assert isinstance(cause, httpx.HTTPStatusError)
        assert cause.response.status_code == (503 if always_fail else 429)
        assert str(exc_info.value) == f"Total timeout ({total_timeout}s) exceeded: {cause}"
    else:
        assert await run() == "ok"
    assert requests == expected_requests
    assert all(request_at < total_timeout for request_at in requests)
    assert sleeps == expected_sleeps


class TestAsyncRetryCall:
    async def test_success_no_retry(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            return "ok"

        result = await async_retry_call(fn, max_retries=3, total_timeout=0.0)
        assert result == "ok"
        assert call_count == 1

    async def test_retries_on_retryable(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise httpx.NetworkError("connection reset")
            return "ok"

        result = await async_retry_call(fn, max_retries=3, base_delay=0.01)
        assert result == "ok"
        assert call_count == 3

    async def test_fatal_error_no_retry(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise httpx.HTTPStatusError(
                "401",
                request=httpx.Request("POST", "http://x"),
                response=httpx.Response(401),
            )

        with pytest.raises(FatalError):
            await async_retry_call(fn, max_retries=3, base_delay=0.01)
        assert call_count == 1

    async def test_timeout_no_retry(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise httpx.ReadTimeout("timed out")

        with pytest.raises(TimeoutError):
            await async_retry_call(fn, max_retries=3, base_delay=0.01)
        assert call_count == 1

    async def test_truncation_no_retry(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise Exception("unterminated string started at")

        with pytest.raises(TruncationError):
            await async_retry_call(fn, max_retries=3, base_delay=0.01)
        assert call_count == 1

    async def test_max_retries_exceeded(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            raise httpx.NetworkError("fail")

        with pytest.raises(RetryableError, match=r"^Max retries \(2\) exceeded: fail$"):
            await async_retry_call(fn, max_retries=2, base_delay=0.01)
        assert call_count == 3

    async def test_retry_after_header(self) -> None:
        call_count = 0

        async def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                resp = httpx.Response(429, headers={"Retry-After": "0.01"})
                raise httpx.HTTPStatusError(
                    "429", request=httpx.Request("POST", "http://x"), response=resp,
                )
            return "ok"

        result = await async_retry_call(fn, max_retries=3, base_delay=0.01)
        assert result == "ok"
        assert call_count == 2


class TestSyncRetryCall:
    def test_success(self) -> None:
        def fn() -> str:
            return "ok"

        assert sync_retry_call(fn, max_retries=3, total_timeout=0.0) == "ok"

    def test_retries_on_retryable(self) -> None:
        call_count = 0

        def fn() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise httpx.NetworkError("fail")
            return "ok"

        result = sync_retry_call(fn, max_retries=3, base_delay=0.01)
        assert result == "ok"

    def test_fatal_no_retry(self) -> None:
        def fn() -> str:
            raise httpx.HTTPStatusError(
                "401",
                request=httpx.Request("POST", "http://x"),
                response=httpx.Response(401),
            )

        with pytest.raises(FatalError):
            sync_retry_call(fn, max_retries=3, base_delay=0.01)
