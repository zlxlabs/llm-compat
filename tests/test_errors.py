"""Tests for llm_compat.errors — error hierarchy and classification."""
from __future__ import annotations

import httpx
import pytest

from llm_compat.errors import (
    ContentPolicyError,
    FatalError,
    JSONParseError,
    LLMError,
    RetryableError,
    TimeoutError,
    TruncationError,
    classify_error,
)
from llm_compat.refusal import RefusalEvidence


class TestErrorHierarchy:
    def test_retryable_is_llm_error(self):
        assert issubclass(RetryableError, LLMError)

    def test_fatal_is_llm_error(self):
        assert issubclass(FatalError, LLMError)

    def test_timeout_is_retryable(self):
        assert issubclass(TimeoutError, RetryableError)

    def test_truncation_is_retryable(self):
        assert issubclass(TruncationError, RetryableError)

    def test_json_parse_error_is_llm_error(self):
        assert issubclass(JSONParseError, LLMError)

    def test_json_parse_error_carries_context(self):
        err = JSONParseError(
            "parse failed",
            raw_content='{"broken',
            model="gpt-4o",
            request_id="abc123",
        )
        assert err.raw_content == '{"broken'
        assert err.model == "gpt-4o"
        assert err.request_id == "abc123"
        assert "parse failed" in str(err)

    def test_content_policy_carries_evidence_and_attempt_layers(self):
        evidence = RefusalEvidence(True, "text_pattern", signal="pattern:test")
        err = ContentPolicyError(
            "refused",
            evidence=evidence,
            attempt_layers={"deepseek-v4": "text_pattern"},
        )
        assert err.evidence == evidence
        assert err.attempt_layers == {"deepseek-v4": "text_pattern"}


class TestClassifyError:
    @pytest.mark.parametrize(
        "exc,expected",
        [
            (httpx.TimeoutException("read timed out"), TimeoutError),
            (httpx.NetworkError("connection reset"), RetryableError),
            (
                httpx.HTTPStatusError(
                    "429",
                    request=httpx.Request("POST", "http://x"),
                    response=httpx.Response(429),
                ),
                RetryableError,
            ),
            (
                httpx.HTTPStatusError(
                    "500",
                    request=httpx.Request("POST", "http://x"),
                    response=httpx.Response(500),
                ),
                RetryableError,
            ),
            (
                httpx.HTTPStatusError(
                    "401",
                    request=httpx.Request("POST", "http://x"),
                    response=httpx.Response(401),
                ),
                FatalError,
            ),
            (
                httpx.HTTPStatusError(
                    "400",
                    request=httpx.Request("POST", "http://x"),
                    response=httpx.Response(400),
                ),
                FatalError,
            ),
            (
                httpx.HTTPStatusError(
                    "403",
                    request=httpx.Request("POST", "http://x"),
                    response=httpx.Response(403),
                ),
                FatalError,
            ),
            (
                httpx.HTTPStatusError(
                    "404",
                    request=httpx.Request("POST", "http://x"),
                    response=httpx.Response(404),
                ),
                FatalError,
            ),
        ],
    )
    def test_classify_httpx_errors(self, exc, expected):
        assert classify_error(exc) == expected

    @pytest.mark.parametrize("code", range(100, 600))
    @pytest.mark.parametrize("policy_body", [False, True])
    def test_http_status_classification_is_unchanged(self, code: int, policy_body: bool) -> None:
        # #71 F07: "blocked" alone is generic access wording, not a content
        # signal, so the policy fixture uses an explicit content-policy marker.
        exc = httpx.HTTPStatusError(
            str(code),
            request=httpx.Request("POST", "http://x"),
            response=httpx.Response(
                code,
                text="content_policy_violation" if policy_body else "ordinary error",
            ),
        )
        expected: type[LLMError] = RetryableError
        if policy_body and code in {400, 403, 451, 500}:
            expected = ContentPolicyError
        elif code in {400, 401, 403, 404}:
            expected = FatalError
        assert classify_error(exc) is expected

    def test_truncation_detected(self):
        err = Exception("unterminated string started at")
        assert classify_error(err) == TruncationError

    def test_unknown_error_is_retryable(self):
        assert classify_error(Exception("something weird")) == RetryableError
