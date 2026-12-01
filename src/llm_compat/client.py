from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any, TypeVar, cast

import httpx
from pydantic import BaseModel

from ._base import BaseClient, _CallSideEffects, _ChatRequest, _ChatResponse
from .errors import IncompleteStreamError
from .retry import _async_retry_call

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_STREAM_TAIL_GRACE_SECONDS = 1.0


class _StreamState:
    """SSE 循环向公开流对象回写终态的小状态盒。

    生成器帧只允许捕获 get_http/payload/state，不得捕获 ChatStream 本身：
    ChatStream 持有生成器、生成器帧再捕获 self 会形成引用环，调用方
    break 丢弃引用后流无法按引用计数终结，连接释放被推迟到循环垃圾
    回收，占满默认连接池后同一客户端后续请求 PoolTimeout（review R1-C P1）。
    """

    __slots__ = ("finish_reason",)

    def __init__(self) -> None:
        self.finish_reason: str | None = None


async def _iterate_sse_stream(
    get_http: Callable[[], httpx.AsyncClient],
    payload: dict[str, Any],
    state: _StreamState,
    total_timeout: float | None,
) -> AsyncGenerator[str, None]:
    request_deadline = None if total_timeout is None else time.monotonic() + total_timeout
    tail_budget: float | None = None
    async with get_http().stream(
        "POST", "/chat/completions", json=payload
    ) as response:
        response.raise_for_status()
        lines = response.aiter_lines()
        while True:
            if tail_budget is None:
                line = await anext(lines, None)
            else:
                if tail_budget <= 0:
                    break
                # Limit the read, not the caller's code between yielded chunks.
                wait_start = time.monotonic()
                try:
                    # Keep the legacy path explicitly gated for the compatibility check.
                    if sys.version_info >= (3, 11):  # noqa: UP036
                        # Read in place: wait_for can swallow external cancellation
                        # when its child task completes at the same time (CPython #86296).
                        tail_timeout = asyncio.timeout(tail_budget)
                        try:
                            async with tail_timeout:
                                line = await anext(lines, None)
                        except TimeoutError:
                            if not tail_timeout.expired():
                                raise
                            break
                    else:
                        # Keep the read task to distinguish deadline cancellation
                        # from a read error.
                        read = asyncio.ensure_future(anext(lines, None))
                        try:
                            line = await asyncio.wait_for(read, timeout=tail_budget)
                        except asyncio.TimeoutError:  # noqa: UP041 (distinct on Python 3.10)
                            if not read.cancelled():
                                raise
                            break
                finally:
                    tail_budget -= max(0.0, time.monotonic() - wait_start)
            if line is None:
                return
            if not line.startswith("data: "):
                continue
            data_str = line[6:].strip()
            if data_str == "[DONE]":
                return
            try:
                chunk = json.loads(data_str)
                choices = chunk.get("choices", [])
                if not choices:
                    continue
                choice = choices[0]
                finish_reason = choice.get("finish_reason")
                if isinstance(finish_reason, str) and finish_reason:
                    state.finish_reason = finish_reason
                    if tail_budget is None:
                        tail_budget = _STREAM_TAIL_GRACE_SECONDS
                        if request_deadline is not None:
                            remaining = max(0.0, request_deadline - time.monotonic())
                            tail_budget = min(tail_budget, remaining)
                delta = choice.get("delta", {})
                content = delta.get("content")
                if content:
                    yield content
            except (json.JSONDecodeError, IndexError, KeyError):
                continue
        logger.warning("SSE stream post-terminal deadline exceeded; closing response")


class ChatStream(AsyncIterator[str]):
    def __init__(self, http: httpx.AsyncClient, payload: dict[str, Any]) -> None:
        self._initialize(lambda: http, payload, total_timeout=None)

    @classmethod
    def _from_http_factory(
        cls,
        get_http: Callable[[], httpx.AsyncClient],
        payload: dict[str, Any],
        total_timeout: float | None = None,
    ) -> ChatStream:
        """Create a stream that resolves its HTTP client when first consumed.

        Args:
            get_http: Function that returns the current HTTP client.
            payload: Request body for the stream.
            total_timeout: Request budget that caps the initial post-terminal I/O budget.

        Returns:
            The unstarted stream.
        """
        stream = cls.__new__(cls)
        stream._initialize(get_http, payload, total_timeout)
        return stream

    def _initialize(
        self,
        get_http: Callable[[], httpx.AsyncClient],
        payload: dict[str, Any],
        total_timeout: float | None = None,
    ) -> None:
        """Initialize the iterator for both direct and deferred construction.

        Args:
            get_http: Function that supplies the HTTP client on first iteration.
            payload: Request body for the stream.
            total_timeout: Request budget that caps the initial post-terminal I/O budget.
        """
        self._state = _StreamState()
        self._finished = False
        # 生成器不捕获 self：调用方丢弃引用后，流对象与生成器按引用计数
        # 立即终结，连接随之释放（与裸 async generator 行为一致）。
        self._iterator = _iterate_sse_stream(get_http, payload, self._state, total_timeout)

    @property
    def finish_reason(self) -> str | None:
        return self._state.finish_reason

    def __aiter__(self) -> ChatStream:
        return self

    async def __anext__(self) -> str:
        if self._finished:
            raise StopAsyncIteration
        try:
            return await self._iterator.__anext__()
        except StopAsyncIteration:
            self._finished = True
            if self._state.finish_reason is None:
                raise IncompleteStreamError(
                    "stream ended without a finish_reason"
                ) from None
            raise
        except BaseException:
            self._finished = True
            raise

    async def aclose(self) -> None:
        if self._finished:
            return
        self._finished = True
        await self._iterator.aclose()


class LLMClient(BaseClient):
    _http: httpx.AsyncClient | None = None
    _semaphore: asyncio.Semaphore | None

    def _get_http(self) -> httpx.AsyncClient:
        if not hasattr(self, "_http") or self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url=self._base_url,
                headers={"Authorization": f"Bearer {self._api_key}"},
                timeout=self._timeout,
            )
        return self._http

    async def close(self) -> None:
        if hasattr(self, "_http") and self._http and not self._http.is_closed:
            await self._http.aclose()

    async def __aenter__(self) -> LLMClient:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    def _get_semaphore(self) -> asyncio.Semaphore | None:
        if self._max_concurrency is not None and self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self._max_concurrency)
        return self._semaphore

    async def _request(self, payload: dict[str, Any]) -> dict[str, Any]:
        http = self._get_http()
        response = await http.post("/chat/completions", json=payload)
        response.raise_for_status()
        return cast(dict[str, Any], response.json())

    async def _single_chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        request_id: str,
        *,
        reasoning_effort: str | None = None,
        remaining_timeout: float | None = None,
        **extra: Any,
    ) -> tuple[dict[str, Any], int]:
        payload = self._build_payload(model, messages, reasoning_effort, **extra)
        self._log_single_chat(payload, request_id, messages)

        start = time.monotonic()
        timeout = remaining_timeout if remaining_timeout is not None else self._total_timeout

        async def _call(check_deadline: Callable[[], None]) -> dict[str, Any]:
            """Send one attempt, rechecking its budget after waiting for a slot.

            Args:
                check_deadline: Retry-layer check for the current call's deadline.

            Returns:
                The decoded response body.
            """
            sem = self._get_semaphore()
            if sem is not None:
                async with sem:
                    check_deadline()
                    return await self._request(payload)
            return await self._request(payload)

        data = await _async_retry_call(
            _call,
            max_retries=self._max_retries,
            base_delay=self._base_delay,
            max_delay=self._max_delay,
            total_timeout=timeout,
        )

        latency_ms = int((time.monotonic() - start) * 1000)
        return data, latency_ms

    async def _drive_chat(
        self,
        gen: Any,
    ) -> Any:
        request: _ChatRequest = next(gen)
        while True:
            try:
                data, latency_ms = await self._single_chat(
                    request.model, request.messages, request.request_id,
                    reasoning_effort=request.reasoning_effort,
                    remaining_timeout=request.remaining_timeout,
                    **request.extra,
                )
                response = _ChatResponse(data=data, latency_ms=latency_ms)
            except Exception as e:
                response = _ChatResponse(error=e)
            try:
                request = gen.send(response)
            except StopIteration as si:
                return si.value

    async def _finish_driven_chat(
        self,
        model: str,
        gen: Any,
        effects: _CallSideEffects,
    ) -> Any:
        try:
            result = await self._drive_chat(gen)
        except Exception as e:
            try:
                self._invoke_on_error(model, e)
            finally:
                await self._report_call_refusals(effects, result=None)
            raise
        try:
            self._invoke_on_success(model, result.latency_ms)
        finally:
            await self._report_call_refusals(effects, result=result)
        return result

    async def chat(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        reasoning_effort: str | None = None,
        **extra: Any,
    ) -> Any:
        self._invoke_pre_request(model)
        effects = _CallSideEffects()
        gen = self._chat_orchestrator(
            model, messages,
            reasoning_effort=reasoning_effort,
            _call_effects=effects,
            **extra,
        )
        return await self._finish_driven_chat(model, gen, effects)

    async def _report_call_refusals(
        self,
        effects: _CallSideEffects,
        *,
        result: Any | None,
    ) -> None:
        if not effects.refusal_reports or not self._collector:
            return
        fallback_model = getattr(result, "model", None) if result is not None else None
        fallback_chain = getattr(result, "fallback_chain", None) if result is not None else None
        for report in effects.refusal_reports:
            try:
                preview = self._collector.extract_preview(report["messages"])
                await self._collector.report_refusal(
                    model=report["model"],
                    provider=report.get("provider", ""),
                    request_id=report.get("request_id", ""),
                    input_text=preview,
                    response_preview=report.get("response_preview", ""),
                    message_count=report.get("message_count", 0),
                    has_images=report.get("has_images", False),
                    detection_layer=report.get("detection_layer", ""),
                    http_status=report.get("http_status"),
                    finish_reason=report.get("finish_reason"),
                    fallback_model=fallback_model,
                    fallback_chain=fallback_chain,
                    evidence=report.get("evidence"),
                )
            except Exception:
                pass

    async def chat_json(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        schema: type[T] | None = None,
        json_schema: dict[str, Any] | None = None,
        self_correction: bool = False,
        max_retries: int = 2,
        reasoning_effort: str | None = None,
        **extra: Any,
    ) -> Any:
        self._invoke_pre_request(model)
        effects = _CallSideEffects()
        gen = self._json_chat_orchestrator(
            model, messages,
            schema=schema, json_schema=json_schema,
            self_correction=self_correction, max_retries=max_retries,
            reasoning_effort=reasoning_effort,
            _call_effects=effects,
            **extra,
        )
        return await self._finish_driven_chat(model, gen, effects)

    def chat_stream(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        reasoning_effort: str | None = None,
        **extra: Any,
    ) -> ChatStream:
        import uuid

        request_id = uuid.uuid4().hex[:8]
        extra = self._filter_direct_extra(extra)
        payload = self._build_payload(model, messages, reasoning_effort, stream=True, **extra)
        self._log_single_chat(payload, request_id, messages)

        return ChatStream._from_http_factory(self._get_http, payload, self._total_timeout)

    async def chat_image(
        self,
        model: str,
        text: str,
        *,
        image_data: bytes,
        media_type: str,
        reasoning_effort: str | None = None,
        **extra: Any,
    ) -> Any:
        messages = self._build_image_messages(text, image_data, media_type)
        return await self.chat(model, messages, reasoning_effort=reasoning_effort, **extra)

    async def chat_images(
        self,
        model: str,
        text: str,
        *,
        images: list[tuple[bytes, str]],
        reasoning_effort: str | None = None,
        **extra: Any,
    ) -> Any:
        messages = self._build_multi_image_messages(text, images)
        return await self.chat(model, messages, reasoning_effort=reasoning_effort, **extra)
