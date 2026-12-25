from __future__ import annotations

import base64
import json
import logging
import re
import time
import uuid
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, Literal, TypeVar

import httpx
from pydantic import BaseModel

from ._collector import CollectorClient
from ._compat import normalize_reasoning_effort
from ._keyword_cache import get_cache_version, get_cached_keywords
from ._messages import _message_text
from ._trace import _CallTraceBuilder
from ._types import ChatResult, LLMStats, TokenUsage
from .errors import (
    ContentPolicyError,
    JSONParseError,
    LLMCallError,
    SkipRequestError,
    describe_error,
)
from .fallback import filter_by_modality, resolve_fallback_chain
from .json_utils import (
    parse_json,
    parse_json_model,
    pydantic_to_json_schema,
)
from .providers import (
    build_request_payload,
    describe_from_payload,
    detect_provider,
    get_provider_caps,
)
from .refusal import (
    RefusalDetector,
    RefusalEvidence,
    RefusalPolicy,
    _log_refusal,
    detect_refusal,
)
from .sensitive import SensitiveDetector

logger = logging.getLogger(__name__)

_DIRECT_EXTRA_RESERVED_KEYS = frozenset({"thinking", "stream"})

T = TypeVar("T", bound=BaseModel)


def _is_format_error(error: Exception) -> bool:
    current: BaseException | None = error
    while current is not None:
        if isinstance(current, httpx.HTTPStatusError) and current.response.status_code == 400:
            body = current.response.text
            try:
                payload = current.response.json()
            except ValueError:
                pass
            else:
                if isinstance(payload, dict):
                    error_payload = payload.get("error")
                    if isinstance(error_payload, str):
                        body = error_payload
                    elif isinstance(error_payload, dict):
                        for key in ("message", "detail", "description"):
                            value = error_payload.get(key)
                            if isinstance(value, str):
                                body = value
                                break
                        else:
                            return False
                    else:
                        return False
                elif isinstance(payload, str):
                    body = payload
                else:
                    return False
            body = body.lower()
            body = re.sub(
                r"\\?(['\"])(response_format|json_schema)\\?\1",
                r"\2",
                body,
            )
            schema_feature = r"(?:keyword|property|field|constraint)"
            if re.search(
                rf"(?:\bjson_schema\b.{{0,60}}\b{schema_feature}\b|"
                rf"\b{schema_feature}\b.{{0,60}}\bjson_schema\b)",
                body,
            ):
                return False
            format_target = (
                r"(?:response_format(?:\s+json_schema)?|json_schema|structured outputs?)"
            )
            explicit_capability_patterns = (
                rf"\b{format_target}\b\s+(?:is\s+|are\s+)?"
                r"(?:unsupported|not supported|unavailable)\b",
                rf"\b(?:unsupported|not supported)\s+{format_target}\b",
                r"\b(?:model|provider|api|endpoint)\b\s+"
                r"(?:does not(?: currently)? support|doesn't support)\s+"
                rf"(?:the\s+)?{format_target}\b"
                r"(?!\s+(?:keyword|property|field|constraint)\b)",
                r"['\"]?response_format['\"]?\s+of\s+type\s+"
                r"['\"]?json_schema['\"]?\s+is\s+not\s+supported\s+"
                r"(?:with|by|for)\s+(?:this\s+)?(?:model|provider|api|endpoint)\b",
            )
            return any(re.search(pattern, body) for pattern in explicit_capability_patterns)
        current = current.__cause__
    return False


def _json_mode(request: _ChatRequest) -> str:
    response_format = request.extra.get("response_format")
    if isinstance(response_format, dict):
        value = response_format.get("type")
        if isinstance(value, str):
            return value
    return "text"


_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=10.0, pool=10.0)


@dataclass
class _ChatRequest:
    model: str
    messages: list[dict[str, Any]]
    request_id: str
    reasoning_effort: str | None
    remaining_timeout: float | None
    extra: dict[str, Any]


@dataclass
class _ChatResponse:
    data: dict[str, Any] | None = None
    latency_ms: int = 0
    error: Exception | None = None


@dataclass
class _CallSideEffects:
    """Call-scoped refusal evidence destined for collector reporting.

    Created at the start of each public chat/chat_json invocation and passed
    down the orchestrator. Never stored on the client instance — concurrent
    calls must not share this container.
    """

    refusal_reports: list[dict[str, Any]] = field(default_factory=list)


class BaseClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: httpx.Timeout | None = None,
        max_retries: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 60.0,
        total_timeout: float = 300.0,
        content_fallbacks: dict[str, list[str]] | None = None,
        refusal_detector: RefusalDetector | None = None,
        refusal_keywords: list[str] | None = None,
        refusal_keywords_url: str | list[str] | None = None,
        refusal_keywords_mode: Literal["extend", "replace"] = "extend",
        refusal_max_content_length: int = 300,
        refusal_head_window: int = 120,
        on_all_refused: Literal["raise", "return_best"] = "return_best",
        sensitive_detector: SensitiveDetector | None = None,
        sensitive_words_url: str | list[str] | None = None,
        collector_url: str | None = None,
        collector_project: str = "",
        collector_api_key: str = "",
        max_concurrency: int | None = None,
        on_success: Callable[[str, int], None] | None = None,
        on_error: Callable[[str, Exception], None] | None = None,
        pre_request: Callable[[str], bool] | None = None,
        strict_unknown_models: bool = False,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout or _DEFAULT_TIMEOUT
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._total_timeout = total_timeout
        self._content_fallbacks = content_fallbacks
        self._refusal_detector = refusal_detector
        self._refusal_keywords_manual = refusal_keywords
        self._refusal_keywords_mode = refusal_keywords_mode
        self._refusal_max_content_length = refusal_max_content_length
        self._refusal_head_window = refusal_head_window
        self._on_all_refused = on_all_refused
        self._refusal_keywords_urls: list[str] = []
        if refusal_keywords_url:
            if isinstance(refusal_keywords_url, str):
                self._refusal_keywords_urls = [refusal_keywords_url]
            else:
                self._refusal_keywords_urls = list(refusal_keywords_url)
            for url in self._refusal_keywords_urls:
                get_cached_keywords(url)
        self._sensitive_detector = sensitive_detector
        self._sensitive_words_urls: list[str] = []
        self._sensitive_manual_words: list[str] = []
        self._sensitive_detector_cached: SensitiveDetector | None = None
        self._sensitive_version_sum: int = 0
        if sensitive_words_url:
            if isinstance(sensitive_words_url, str):
                self._sensitive_words_urls = [sensitive_words_url]
            else:
                self._sensitive_words_urls = list(sensitive_words_url)
            for url in self._sensitive_words_urls:
                get_cached_keywords(url)
            if sensitive_detector:
                self._sensitive_manual_words = sensitive_detector.words
                self._sensitive_detector = None
        self._collector: CollectorClient | None = None
        if collector_url:
            self._collector = CollectorClient(
                url=collector_url, project=collector_project, api_key=collector_api_key,
            )
        self._max_concurrency = max_concurrency
        self._semaphore: Any = None
        self._on_success = on_success
        self._on_error = on_error
        self._pre_request = pre_request
        self._strict_unknown_models = strict_unknown_models
        self.stats = LLMStats()

    def _record_terminal_success(self, result: ChatResult) -> ChatResult:
        tokens = result.usage.total_tokens if result.usage is not None else 0
        self.stats.record_success(
            model=result.model, latency_ms=result.latency_ms, tokens=tokens
        )
        return result

    def _record_terminal_error(self, model: str, error: Exception) -> None:
        self.stats.record_error(model=model, error_type=type(error).__name__)

    def _note_refusal_report(
        self,
        effects: _CallSideEffects,
        *,
        model: str,
        provider: str,
        request_id: str,
        messages: list[dict[str, Any]],
        detection_layer: str,
        evidence: RefusalEvidence,
        http_status: int | None,
        finish_reason: str | None,
        response_preview: str,
    ) -> None:
        effects.refusal_reports.append(
            {
                "model": model,
                "provider": provider,
                "request_id": request_id,
                "messages": messages,
                "message_count": len(messages),
                "has_images": self._has_vision_content(messages),
                "detection_layer": detection_layer,
                "evidence": evidence.to_dict(),
                "http_status": http_status,
                "finish_reason": finish_reason,
                "response_preview": response_preview[:200],
            }
        )

    def _get_refusal_keywords(self) -> list[str] | None:
        all_words: set[str] = set()
        if self._refusal_keywords_manual:
            all_words.update(self._refusal_keywords_manual)
        for url in self._refusal_keywords_urls:
            all_words.update(get_cached_keywords(url))
        no_urls = not self._refusal_keywords_urls
        if not all_words and no_urls and self._refusal_keywords_manual is None:
            return None
        return list(all_words)

    def _get_sensitive_detector(self) -> SensitiveDetector | None:
        if not self._sensitive_words_urls:
            return self._sensitive_detector
        version_sum = sum(
            get_cache_version(url) for url in self._sensitive_words_urls
        )
        if (
            self._sensitive_detector_cached is not None
            and version_sum == self._sensitive_version_sum
        ):
            return self._sensitive_detector_cached
        all_words: set[str] = set()
        if self._sensitive_manual_words:
            all_words.update(self._sensitive_manual_words)
        for url in self._sensitive_words_urls:
            all_words.update(get_cached_keywords(url))
        self._sensitive_detector_cached = SensitiveDetector(words=list(all_words))
        self._sensitive_version_sum = version_sum
        return self._sensitive_detector_cached

    @staticmethod
    def _filter_reserved_payload_fields(
        fields: dict[str, Any],
        *,
        source: str,
        reserved_keys: frozenset[str],
    ) -> dict[str, Any]:
        filtered: dict[str, Any] = {}
        for key, value in fields.items():
            if key in reserved_keys:
                guidance = (
                    "Use chat_stream to enable streaming."
                    if key == "stream"
                    else "Use reasoning_effort to control thinking."
                )
                logger.warning(
                    "%s attempted to override reserved request field %s; "
                    "dropping value. %s",
                    source,
                    key,
                    guidance,
                )
                continue
            filtered[key] = value
        return filtered

    @classmethod
    def _filter_direct_extra(cls, extra: dict[str, Any]) -> dict[str, Any]:
        return cls._filter_reserved_payload_fields(
            extra,
            source="extra",
            reserved_keys=_DIRECT_EXTRA_RESERVED_KEYS,
        )

    def _build_payload(
        self,
        model: str,
        messages: list[dict[str, Any]],
        reasoning_effort: str | None = None,
        *,
        stream: bool | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        effort = normalize_reasoning_effort(reasoning_effort)
        filtered_extra = self._filter_direct_extra(extra)
        base: dict[str, Any] = {"model": model, "messages": messages, **filtered_extra}
        if stream is not None:
            base["stream"] = stream
        return build_request_payload(
            model,
            effort,
            base,
            strict=self._strict_unknown_models,
        )

    def _extract_result(
        self,
        data: Any,
        *,
        model: str,
        provider: str,
        latency_ms: int,
        request_id: str,
        fallback_from: str | None = None,
        fallback_chain: list[str] | None = None,
    ) -> ChatResult:
        if not isinstance(data, dict):
            raise LLMCallError("Response must be a dict", error_kind="malformed_response")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMCallError(
                "Response choices must be a non-empty list", error_kind="malformed_response"
            )
        choice = choices[0]
        if not isinstance(choice, dict):
            raise LLMCallError("First choice must be a dict", error_kind="malformed_response")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise LLMCallError("Choice message must be a dict", error_kind="malformed_response")
        content = message.get("content") or ""
        finish_reason = choice.get("finish_reason")
        usage_data = data.get("usage")
        usage = None
        if isinstance(usage_data, dict):
            details = usage_data.get("completion_tokens_details")
            values = [usage_data.get(key) for key in (
                "prompt_tokens", "completion_tokens", "total_tokens"
            )]
            values.append(details.get("reasoning_tokens") if isinstance(details, dict) else None)
            valid = [value if isinstance(value, int) and not isinstance(value, bool) else None
                     for value in values]
            if any(value is not None for value in valid):
                usage = TokenUsage(*(value if value is not None else 0 for value in valid))

        logger.info("[%s] LLM response | latency=%dms | usage=%s", request_id, latency_ms, usage)

        return ChatResult(
            content=content,
            usage=usage,
            latency_ms=latency_ms,
            request_id=request_id,
            model=model,
            provider=provider,
            fallback_from=fallback_from,
            fallback_chain=fallback_chain or [],
            finish_reason=finish_reason,
        )

    @staticmethod
    def _has_tool_calls(data: dict[str, Any] | None) -> bool:
        if not isinstance(data, dict):
            return False
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            return False
        choice = choices[0]
        if not isinstance(choice, dict):
            return False
        message = choice.get("message")
        if not isinstance(message, dict):
            return False
        tool_calls = message.get("tool_calls")
        return isinstance(tool_calls, list) and len(tool_calls) > 0

    @staticmethod
    def _has_vision_content(messages: list[dict[str, Any]]) -> bool:
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "image_url":
                        return True
        return False

    @staticmethod
    def _build_image_messages(
        text: str, image_data: bytes, media_type: str,
    ) -> list[dict[str, Any]]:
        b64 = base64.b64encode(image_data).decode()
        return [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{b64}"}},
                ],
            }
        ]

    @staticmethod
    def _build_multi_image_messages(
        text: str, images: list[tuple[bytes, str]],
    ) -> list[dict[str, Any]]:
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        for img_data, img_type in images:
            b64 = base64.b64encode(img_data).decode()
            content.append(
                {"type": "image_url", "image_url": {"url": f"data:{img_type};base64,{b64}"}}
            )
        return [{"role": "user", "content": content}]

    def _simple_attempt(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        request_id: str,
        reasoning_effort: str | None = None,
        remaining_timeout: float | None = None,
        **extra: Any,
    ) -> Generator[_ChatRequest, _ChatResponse, ChatResult]:
        detection = detect_provider(model)
        provider = detection.family
        payload = self._build_payload(model, messages, reasoning_effort, **extra)
        self._log_single_chat(payload, request_id, messages)

        resp = yield _ChatRequest(
            model=model, messages=messages, request_id=request_id,
            reasoning_effort=reasoning_effort, remaining_timeout=remaining_timeout,
            extra=extra,
        )
        if resp.error:
            raise resp.error

        # Logical-call success is recorded by the orchestrator after this returns.
        return self._extract_result(
            resp.data, model=model, provider=provider,
            latency_ms=resp.latency_ms, request_id=request_id,
        )

    def _json_attempt(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        request_id: str,
        schema: type[T] | None = None,
        json_schema: dict[str, Any] | None = None,
        self_correction: bool = False,
        max_retries: int = 2,
        reasoning_effort: str | None = None,
        remaining_timeout: float | None = None,
        **extra: Any,
    ) -> Generator[_ChatRequest, _ChatResponse, ChatResult]:
        detection = detect_provider(model)
        provider = detection.family
        working_messages = list(messages)
        attempts = 0
        fallback_to_json_object = False

        while True:
            payload, effective_mode, final_messages = self._build_json_payload(
                model, working_messages,
                schema=schema, json_schema=json_schema,
                reasoning_effort=reasoning_effort,
                force_json_object=fallback_to_json_object, **extra,
            )

            self.stats.record_json_mode(effective_mode)
            self._log_single_chat(payload, request_id, final_messages)

            resp = yield _ChatRequest(
                model=model, messages=final_messages, request_id=request_id,
                reasoning_effort=reasoning_effort, remaining_timeout=remaining_timeout,
                extra={**extra, "response_format": payload.get("response_format")},
            )

            if resp.error:
                if (
                    effective_mode == "json_schema"
                    and not fallback_to_json_object
                    and _is_format_error(resp.error)
                ):
                    logger.warning(
                        "[%s] json_schema rejected by API, falling back to json_object",
                        request_id,
                    )
                    fallback_to_json_object = True
                    continue
                raise resp.error

            # Not a logical-call terminal: JSON parse/schema checks still follow.
            result = self._extract_result(
                resp.data, model=model, provider=provider,
                latency_ms=resp.latency_ms, request_id=request_id,
            )

            try:
                if schema is not None:
                    parsed = parse_json_model(result.content, schema)
                else:
                    parsed = parse_json(result.content)
                result.parsed = parsed
                if attempts > 0:
                    self.stats.record_json_self_correction()
                return result
            except (ValueError, Exception) as parse_err:
                self.stats.record_json_parse_failure()
                attempts += 1

                if not self_correction or attempts > max_retries:
                    raise JSONParseError(
                        str(parse_err),
                        raw_content=result.content,
                        model=model,
                        request_id=request_id,
                    ) from parse_err

                working_messages = list(messages) + [
                    {"role": "assistant", "content": result.content},
                    {
                        "role": "user",
                        "content": (
                            f"Your response failed JSON parsing. Error: {parse_err}. "
                            "Please return valid JSON matching the schema."
                        ),
                    },
                ]

    def _content_fallback_orchestrator(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        attempt_fn: Callable[..., Generator[_ChatRequest, _ChatResponse, ChatResult]],
        parse_candidate: Callable[[str], Any] | None = None,
        reasoning_effort: str | None = None,
        _call_effects: _CallSideEffects | None = None,
        **extra: Any,
    ) -> Generator[_ChatRequest, _ChatResponse, ChatResult]:
        effects = _call_effects if _call_effects is not None else _CallSideEffects()
        request_id = uuid.uuid4().hex[:8]
        # Filter before calling _build_payload because ``stream`` is now a named
        # parameter and Python would otherwise bind a caller's **extra value to it.
        extra = self._filter_direct_extra(extra)
        trace = _CallTraceBuilder(request_id=request_id, requested_model=model)
        chain = resolve_fallback_chain(model, self._content_fallbacks)
        deadline_start = time.monotonic()

        models_to_try = [model]
        prescan_skipped = False

        sensitive = self._get_sensitive_detector()
        if not chain:
            trace.add_route_decision(
                model=model,
                action="selected",
                reason="no_fallback_config",
            )
        elif sensitive is None:
            trace.add_route_decision(
                model=model,
                action="selected",
                reason="prescan_not_configured",
            )
        elif not sensitive.is_available:
            trace.add_route_decision(
                model=model,
                action="selected",
                reason="prescan_unavailable",
            )
        else:
            texts = [_message_text(msg) for msg in messages]
            if sensitive.contains_any(texts):
                self.stats.record_prescan_skip()
                needs_vision = self._has_vision_content(messages)
                effective_chain = filter_by_modality(
                    chain,
                    needs_vision=needs_vision,
                    strict=self._strict_unknown_models,
                )
                if effective_chain:
                    models_to_try = effective_chain
                    prescan_skipped = True
                    trace.add_route_decision(
                        model=model,
                        action="skipped",
                        reason="sensitive_match",
                    )
                    logger.info(
                        "[%s] LLM prescan | sensitive words detected | skipping %s → %s",
                        request_id, model, effective_chain[0],
                    )
                else:
                    trace.add_route_decision(
                        model=model,
                        action="selected",
                        reason="no_eligible_fallback",
                    )
            else:
                trace.add_route_decision(
                    model=model,
                    action="selected",
                    reason="prescan_miss",
                )

        attempted: list[str] = []
        last_content = ""
        last_error: ContentPolicyError | None = None
        last_evidence: RefusalEvidence | None = None
        refusal_candidates: list[dict[str, Any]] = []
        attempt_layers: dict[str, str] = {}
        rescue_failure = ""

        def rescue_best_candidate() -> ChatResult | None:
            nonlocal rescue_failure
            if self._on_all_refused != "return_best":
                return None
            inferred = [
                candidate
                for candidate in refusal_candidates
                if candidate["evidence"].is_inferred and candidate["content"]
            ]
            if not inferred:
                return None
            best = max(inferred, key=lambda candidate: len(candidate["content"]))
            try:
                parsed = parse_candidate(best["content"]) if parse_candidate is not None else None
                # Rescue success is recorded below after parse/schema succeed.
                result = self._extract_result(
                    best["data"],
                    model=best["model"],
                    provider=best["provider"],
                    latency_ms=best["latency_ms"],
                    request_id=request_id,
                )
                if parse_candidate is not None:
                    result.parsed = parsed
            except Exception as error:
                rescue_failure = f"best candidate rescue failed: {error}"
                return None

            result.fallback_from = model
            result.fallback_chain = attempted
            result.refusal_suspected = True
            result.refusal_evidence = best["evidence"]
            result.trace = trace.freeze(
                final_outcome="content_policy_recovered",
                final_model=result.model,
            )
            return self._record_terminal_success(result)

        def refusal_summary() -> str:
            return ", ".join(
                f"{candidate}={attempt_layers.get(candidate, 'unknown')}"
                for candidate in attempted
            )

        for current_model in models_to_try:
            elapsed = time.monotonic() - deadline_start
            remaining = self._total_timeout - elapsed
            if remaining <= 0 and attempted:
                break

            current_provider = detect_provider(current_model).family

            if attempted:
                trace.add_route_decision(
                    model=current_model,
                    action="selected",
                    reason="content_policy_fallback",
                )
                logger.info(
                    "[%s] LLM fallback | from=%s → to=%s | attempt=%d/%d",
                    request_id, model, current_model,
                    len(attempted), len(models_to_try),
                )

            inner = attempt_fn(
                current_model, messages,
                request_id=request_id,
                reasoning_effort=reasoning_effort,
                remaining_timeout=remaining if attempted else None,
                **extra,
            )

            try:
                request = next(inner)
                request_number = 0
                previous_json_mode: str | None = None
                while True:
                    current_json_mode = _json_mode(request)
                    if request_number == 0:
                        if attempted:
                            trigger = "content_fallback"
                        elif prescan_skipped:
                            trigger = "sensitive_prescan"
                        else:
                            trigger = "primary"
                    elif (
                        previous_json_mode == "json_schema"
                        and current_json_mode == "json_object"
                    ):
                        trigger = "schema_downgrade"
                    else:
                        trigger = "self_correction"

                    attempt_started = time.monotonic()
                    response: _ChatResponse = yield request
                    attempt_latency_ms = response.latency_ms or int(
                        (time.monotonic() - attempt_started) * 1000
                    )

                    has_fallback = bool(chain) or len(models_to_try) > 1

                    if response.error:
                        error_kind, http_status = describe_error(response.error)
                        if _is_format_error(response.error):
                            error_kind = "unsupported_response_format"
                        trace.add_model_attempt(
                            model=current_model,
                            provider=current_provider,
                            json_mode=current_json_mode,
                            trigger=trigger,
                            outcome="error",
                            error_kind=error_kind,
                            http_status=http_status,
                            latency_ms=attempt_latency_ms,
                            detection_layer=(
                                "http_error"
                                if isinstance(response.error, ContentPolicyError)
                                else None
                            ),
                        )

                    if response.error and isinstance(response.error, ContentPolicyError):
                        http_evidence = RefusalEvidence(
                            is_refusal=True,
                            layer="http_error",
                            signal="http_error",
                        )
                        _log_refusal(http_evidence, model=current_model)
                        attempt_layers[current_model] = http_evidence.layer
                        inner.close()
                        self._note_refusal_report(
                            effects,
                            model=current_model,
                            provider=current_provider,
                            request_id=request_id,
                            messages=messages,
                            detection_layer="http_error",
                            evidence=http_evidence,
                            http_status=http_status,
                            finish_reason=None,
                            response_preview=str(response.error),
                        )
                        raise ContentPolicyError(
                            f"Model {current_model} refused the request ({http_evidence.layer})",
                            http_status=http_status,
                            evidence=http_evidence,
                            attempt_layers={current_model: http_evidence.layer},
                        ) from response.error

                    response_is_refusal = False
                    if isinstance(response.data, dict) and response.data and not response.error:
                        evidence = detect_refusal(
                            response.data,
                            self._refusal_detector,
                            policy=RefusalPolicy(
                                max_content_length=self._refusal_max_content_length,
                                head_window=self._refusal_head_window,
                                keywords_mode=self._refusal_keywords_mode,
                                extra_keywords=tuple(self._get_refusal_keywords() or ()),
                            ),
                            model=current_model,
                            provider=current_provider,
                        )
                        choices = response.data.get("choices")
                        choice = choices[0] if isinstance(choices, list) and choices else {}
                        if not isinstance(choice, dict):
                            choice = {}
                        message = choice.get("message")
                        # Give empty text the existing malformed-response fallback path.
                        if (
                            has_fallback
                            and not evidence.is_refusal
                            and parse_candidate is None
                            and choice.get("finish_reason") == "stop"
                            and isinstance(message, dict)
                            and message.get("content") == ""
                            and not self._has_tool_calls(response.data)
                        ):
                            evidence = RefusalEvidence(
                                is_refusal=True,
                                layer="malformed",
                                signal="content_empty",
                                content_length=0,
                                finish_reason="stop",
                            )
                        response_is_refusal = evidence.is_refusal and (
                            evidence.layer == "structured_signal" or has_fallback
                        )
                        if response_is_refusal:
                            _log_refusal(evidence, model=current_model)
                        trace.add_model_attempt(
                            model=current_model,
                            provider=current_provider,
                            json_mode=current_json_mode,
                            trigger=trigger,
                            outcome="response_received",
                            latency_ms=attempt_latency_ms,
                            response_classification=(
                                "content_policy" if response_is_refusal else None
                            ),
                            detection_layer=(
                                evidence.layer if response_is_refusal else None
                            ),
                            finish_reason=(
                                choice.get("finish_reason") if response_is_refusal else None
                            ),
                        )
                        if response_is_refusal:
                            inner.close()
                            last_content = (
                                message.get("content", "")
                                if isinstance(message, dict)
                                else ""
                            ) or ""
                            if not isinstance(last_content, str):
                                last_content = ""
                            last_evidence = evidence
                            attempt_layers[current_model] = evidence.layer
                            refusal_candidates.append({
                                "data": response.data,
                                "content": last_content,
                                "model": current_model,
                                "provider": current_provider,
                                "latency_ms": attempt_latency_ms,
                                "evidence": evidence,
                            })
                            self._note_refusal_report(
                                effects,
                                model=current_model,
                                provider=current_provider,
                                request_id=request_id,
                                messages=messages,
                                detection_layer=evidence.layer,
                                evidence=evidence,
                                http_status=None,
                                finish_reason=choice.get("finish_reason"),
                                response_preview=last_content,
                            )
                            raise ContentPolicyError(
                                f"Model {current_model} refused the request ({evidence.layer})",
                                evidence=evidence,
                                attempt_layers={current_model: evidence.layer},
                            )

                    try:
                        request = inner.send(response)
                    except StopIteration as si:
                        result: ChatResult = si.value
                        if (
                            parse_candidate is None
                            and result.content == ""
                            and not self._has_tool_calls(response.data)
                        ):
                            raise LLMCallError(
                                f"Model {result.model} returned no deliverable text "
                                f"(finish_reason={result.finish_reason!r}); "
                                "refusing to record success",
                                error_kind="malformed_response",
                            ) from None
                        if attempted or prescan_skipped:
                            result.fallback_from = model
                            result.fallback_chain = attempted
                        result.trace = trace.freeze(
                            final_outcome="success",
                            final_model=result.model,
                        )
                        return self._record_terminal_success(result)
                    previous_json_mode = current_json_mode
                    request_number += 1

            except ContentPolicyError as error:
                last_error = error
                attempted.append(current_model)
                self.stats.record_fallback(refused_model=current_model)

                if not chain or (current_model == models_to_try[-1]):
                    needs_vision = self._has_vision_content(messages)
                    effective_chain = filter_by_modality(
                        chain or [],
                        needs_vision=needs_vision,
                        strict=self._strict_unknown_models,
                    )
                    remaining_models = [
                        candidate
                        for candidate in effective_chain
                        if candidate not in attempted and candidate not in models_to_try
                    ]
                    models_to_try.extend(remaining_models)

                    if current_model == models_to_try[-1]:
                        rescued = rescue_best_candidate()
                        if rescued is not None:
                            return rescued
                        terminal_error = ContentPolicyError(
                            f"All models refused: {attempted} ({refusal_summary()})"
                            + (f"; {rescue_failure}" if rescue_failure else ""),
                            attempted_models=attempted,
                            raw_content=last_content,
                            original_model=model,
                            http_status=describe_error(error)[1],
                            evidence=error.evidence or last_evidence,
                            attempt_layers=dict(attempt_layers),
                            trace=trace.freeze(
                                final_outcome="content_policy",
                                final_model=current_model,
                            ),
                        )
                        self._record_terminal_error(current_model, terminal_error)
                        raise terminal_error from error
                continue

            except Exception as error:
                self._record_terminal_error(current_model, error)
                if isinstance(error, LLMCallError):
                    error_kind, http_status = describe_error(error)
                    error.error_kind = error_kind
                    error.http_status = http_status
                    error.trace = trace.freeze(
                        final_outcome=error_kind,
                        final_model=current_model,
                    )
                raise

        rescued = rescue_best_candidate()
        if rescued is not None:
            return rescued
        terminal_error = ContentPolicyError(
            f"All models refused: {attempted} ({refusal_summary()})"
            + (f"; {rescue_failure}" if rescue_failure else ""),
            attempted_models=attempted,
            raw_content=last_content,
            original_model=model,
            http_status=(describe_error(last_error)[1] if last_error is not None else None),
            evidence=(last_error.evidence if last_error is not None else None) or last_evidence,
            attempt_layers=dict(attempt_layers),
            trace=trace.freeze(
                final_outcome="content_policy",
                final_model=attempted[-1] if attempted else None,
            ),
        )
        self._record_terminal_error(
            attempted[-1] if attempted else model, terminal_error
        )
        if last_error is not None:
            raise terminal_error from last_error
        raise terminal_error

    def _chat_orchestrator(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        reasoning_effort: str | None = None,
        _call_effects: _CallSideEffects | None = None,
        **extra: Any,
    ) -> Generator[_ChatRequest, _ChatResponse, ChatResult]:
        return (yield from self._content_fallback_orchestrator(
            model, messages,
            attempt_fn=self._simple_attempt,
            reasoning_effort=reasoning_effort,
            _call_effects=_call_effects,
            **extra,
        ))

    def _invoke_pre_request(self, model: str) -> None:
        if self._pre_request is not None:
            result = self._pre_request(model)
            if result is False:
                raise SkipRequestError(f"pre_request hook returned False for model={model}")

    def _invoke_on_success(self, model: str, latency_ms: int) -> None:
        if self._on_success is not None:
            try:
                self._on_success(model, latency_ms)
            except Exception:
                logger.warning("on_success hook raised an exception", exc_info=True)

    def _invoke_on_error(self, model: str, error: Exception) -> None:
        if self._on_error is not None:
            try:
                self._on_error(model, error)
            except Exception:
                logger.warning("on_error hook raised an exception", exc_info=True)

    @staticmethod
    def _inject_schema_prompt(
        messages: list[dict[str, Any]],
        schema_dict: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Append JSON schema instruction to messages for json_object mode."""
        hint = (
            "\n\nRespond with valid JSON matching this schema:\n```json\n"
            + json.dumps(schema_dict, ensure_ascii=False)
            + "\n```"
        )
        msgs = [msg.copy() for msg in messages]
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") != "user":
                continue
            content = msgs[i].get("content")
            if isinstance(content, str):
                msgs[i]["content"] = content + hint
                return msgs
            if isinstance(content, list):
                msgs[i]["content"] = list(content) + [{"type": "text", "text": hint}]
                return msgs
        msgs.append({"role": "user", "content": hint.lstrip()})
        return msgs

    def _build_json_payload(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        schema: type[BaseModel] | None = None,
        json_schema: dict[str, Any] | None = None,
        reasoning_effort: str | None = None,
        force_json_object: bool = False,
        **extra: Any,
    ) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
        detection = detect_provider(model)
        family = detection.family
        caps = get_provider_caps(family)
        json_mode = caps["json_mode"]
        if self._strict_unknown_models and not detection.matched:
            logger.warning(
                "strict_unknown_models: model %r did not match any known provider family; "
                "downgrading json_mode to 'json_object' instead of guessing support.",
                model,
            )
            json_mode = "json_object"

        use_json_schema = not force_json_object and json_mode == "json_schema"

        if json_schema is not None and use_json_schema:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": "CustomSchema",
                    "strict": True,
                    "schema": json_schema,
                },
            }
            effective_mode = "json_schema"
        elif schema is not None and use_json_schema:
            response_format = {
                "type": "json_schema",
                "json_schema": pydantic_to_json_schema(schema),
            }
            effective_mode = "json_schema"
        else:
            response_format = {"type": "json_object"}
            effective_mode = "json_object"
            schema_dict = json_schema or (
                schema.model_json_schema() if schema is not None else None
            )
            if schema_dict is not None:
                messages = self._inject_schema_prompt(messages, schema_dict)

        payload = self._build_payload(
            model, messages, reasoning_effort,
            response_format=response_format, **extra,
        )
        return payload, effective_mode, messages

    def _json_chat_orchestrator(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        schema: type[T] | None = None,
        json_schema: dict[str, Any] | None = None,
        self_correction: bool = False,
        max_retries: int = 2,
        reasoning_effort: str | None = None,
        _call_effects: _CallSideEffects | None = None,
        **extra: Any,
    ) -> Generator[_ChatRequest, _ChatResponse, ChatResult]:
        from functools import partial

        # 职责分工（见 docs/guides/integration-guide.md）：
        #   json_schema -> 请求侧，进 API 的 response_format
        #   schema      -> 响应侧，负责反序列化与结构校验
        #
        # 只传 json_schema 时本库不做本地结构校验，这是有意的取舍而非遗漏。
        # 曾尝试在此手写一个 JSON Schema 子集校验器，两轮门禁主审各抓出 2 条 major，
        # finding 全部落在同一边界——子集覆盖范围（enum 的跨类型相等、integer 对
        # 无小数部分 float 的接纳、array 的 items、type 的数组形式、anyOf/$ref 下
        # 部分应用约束导致误拒）。根因在接口契约层：「校验 JSON Schema」这个承诺的
        # 边界无法在零重依赖约束（本库核心只依赖 httpx）下被正确划定。
        #
        # 因此改为「不校验，但不静默」：打一条 warning 让调用方明确知道这一限制。
        # 本仓 P1 红线是「结果错但不报错」，warning 消除的正是其中的「不报错」。
        if json_schema is not None and schema is None:
            logger.warning(
                "chat_json received json_schema without schema; response values will not be "
                "structurally validated. Use schema=<PydanticModel> to enable response validation."
            )

        attempt_fn = partial(
            self._json_attempt,
            schema=schema, json_schema=json_schema,
            self_correction=self_correction, max_retries=max_retries,
        )

        def parse_candidate(content: str) -> Any:
            if schema is not None:
                return parse_json_model(content, schema)
            return parse_json(content)

        return (yield from self._content_fallback_orchestrator(
            model, messages,
            attempt_fn=attempt_fn,
            parse_candidate=parse_candidate,
            reasoning_effort=reasoning_effort,
            _call_effects=_call_effects,
            **extra,
        ))

    def _log_single_chat(
        self,
        payload: dict[str, Any],
        request_id: str,
        messages: list[dict[str, Any]],
    ) -> None:
        desc = describe_from_payload(payload)
        logger.info(
            "[%s] LLM request | model=%s (%s) | thinking=%s | messages=%d",
            request_id, desc["model"], desc["provider"], desc["thinking_mode"], len(messages),
        )
