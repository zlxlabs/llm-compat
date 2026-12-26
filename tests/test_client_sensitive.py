"""Tests for sensitive word pre-detection in LLMClient."""
from __future__ import annotations

import json
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from pytest_httpx import HTTPXMock

from llm_compat import _keyword_cache as keyword_cache
from llm_compat._keyword_cache import _cache_version, _keyword_cache, _polling_urls
from llm_compat.client import LLMClient
from llm_compat.sensitive import SensitiveDetector


def _chat_response(content: str) -> dict:
    return {
        "id": "chatcmpl-123",
        "object": "chat.completion",
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
    }


MESSAGES_CLEAN = [{"role": "user", "content": "正常的问题"}]
MESSAGES_SENSITIVE = [{"role": "user", "content": "包含敏感词的问题"}]


@pytest.fixture(autouse=True)
def _clear_cache():
    _keyword_cache.clear()
    _polling_urls.clear()
    _cache_version.clear()
    yield
    _keyword_cache.clear()
    _polling_urls.clear()
    _cache_version.clear()


class TestSensitivePrescan:
    async def test_sensitive_detected_skips_primary(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=_chat_response("fallback answer"))
        detector = SensitiveDetector(words=["敏感词"])
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
            sensitive_detector=detector,
        ) as client:
            result = await client.chat("deepseek-v4", MESSAGES_SENSITIVE)
            assert result.content == "fallback answer"
            assert result.model == "gpt-4.1-mini"
            assert result.fallback_from == "deepseek-v4"
            assert client.stats.prescan_skips == 1
            assert client.stats.fallback_count == 0

    async def test_clean_input_uses_primary(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=_chat_response("primary answer"))
        detector = SensitiveDetector(words=["敏感词"])
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
            sensitive_detector=detector,
        ) as client:
            result = await client.chat("deepseek-v4", MESSAGES_CLEAN)
            assert result.content == "primary answer"
            assert result.fallback_from is None
            assert client.stats.prescan_skips == 0

    @pytest.mark.parametrize(
        ("suffix", "fallbacks", "expected_model", "action", "reason", "skips"),
        [
            ("敏感词", ["gemini-2.5-flash"], "gemini-2.5-flash", "skipped", "sensitive_match", 1),
            ("敏感词", ["deepseek-v4", "unknown-vision"], "gpt-4.1-mini", "selected",
             "no_eligible_fallback", 0),
            ("正常问题", ["gemini-2.5-flash"], "gpt-4.1-mini", "selected", "prescan_miss", 0),
        ],
        ids=["eligible-vision", "no-eligible-vision", "miss"],
    )
    async def test_chat_image_prescan(
        self, suffix: str, fallbacks: list[str], expected_model: str,
        action: str, reason: str, skips: int,
    ) -> None:
        primary = "gpt-4.1-mini"
        text = "请描述图片。" * 40 + suffix  # Put the keyword past a short preview window.
        requests: list[bytes] = []

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request.content)
            return httpx.Response(200, json=_chat_response("answer"))

        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={primary: fallbacks},
            sensitive_detector=SensitiveDetector(words=["敏感词"]),
            strict_unknown_models=True,
        ) as client:
            client._http = httpx.AsyncClient(
                base_url="https://api.test.com/v1", transport=httpx.MockTransport(handle),
            )
            image = await client.chat_image(
                primary, text, image_data=b"\x00\xff", media_type="image/png",
            )
            assert [json.loads(body)["model"] for body in requests] == [expected_model]
            assert json.loads(requests[0])["messages"] == [{
                "role": "user",
                "content": [
                    {"type": "text", "text": text},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AP8="}},
                ],
            }]
            assert image.model == expected_model
            assert image.trace is not None
            assert [(d.model, d.action, d.reason) for d in image.trace.route_decisions] == [
                (primary, action, reason),
            ]
            assert client.stats.prescan_skips == skips

            if reason == "sensitive_match":
                messages = [{"role": "user", "content": text}]
                plain = await client.chat(primary, messages)
                assert [json.loads(body)["model"] for body in requests] == [expected_model] * 2
                assert json.loads(requests[1])["messages"] == messages
                assert plain.trace is not None
                assert plain.trace.route_decisions == image.trace.route_decisions
                assert client.stats.prescan_skips - skips == skips

    async def test_sensitive_no_fallback_config_uses_primary(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=_chat_response("primary answer"))
        detector = SensitiveDetector(words=["敏感词"])
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            sensitive_detector=detector,
        ) as client:
            result = await client.chat("deepseek-v4", MESSAGES_SENSITIVE)
            assert result.content == "primary answer"
            assert result.fallback_from is None


class TestSensitiveWordsUrl:
    def test_single_url_builds_detector(self):
        _keyword_cache["http://test:8000/words.txt"] = ["敏感词"]
        _cache_version["http://test:8000/words.txt"] = 1
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_words_url="http://test:8000/words.txt",
        )
        detector = client._get_sensitive_detector()
        assert detector is not None
        assert detector.is_available
        assert detector.contains("包含敏感词的文字")

    def test_multiple_urls_merged(self):
        _keyword_cache["http://a:8000/words.txt"] = ["词A"]
        _keyword_cache["http://b:8000/words.txt"] = ["词B"]
        _cache_version["http://a:8000/words.txt"] = 1
        _cache_version["http://b:8000/words.txt"] = 1
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_words_url=["http://a:8000/words.txt", "http://b:8000/words.txt"],
        )
        detector = client._get_sensitive_detector()
        assert detector is not None
        assert detector.contains("包含词A的文字")
        assert detector.contains("包含词B的文字")

    def test_url_plus_manual_detector_merged(self):
        _keyword_cache["http://test:8000/words.txt"] = ["URL词"]
        _cache_version["http://test:8000/words.txt"] = 1
        manual = SensitiveDetector(words=["手动词"])
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_words_url="http://test:8000/words.txt",
            sensitive_detector=manual,
        )
        detector = client._get_sensitive_detector()
        assert detector is not None
        assert detector.contains("包含URL词的文字")
        assert detector.contains("包含手动词的文字")

    def test_url_failure_falls_back_to_manual(self, monkeypatch: pytest.MonkeyPatch):
        # URL cache is empty; intercept cold fetch so no host DNS query happens
        url = "http://unreachable:8000/words.txt"
        requested_urls: list[str] = []

        def handle(request: httpx.Request) -> httpx.Response:
            requested_urls.append(str(request.url))
            raise httpx.ConnectError("connection failed", request=request)

        monkeypatch.setattr(
            keyword_cache,
            "httpx",
            SimpleNamespace(
                Client=partial(httpx.Client, transport=httpx.MockTransport(handle)),
                HTTPStatusError=httpx.HTTPStatusError,
            ),
        )
        manual = SensitiveDetector(words=["手动词"])
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_words_url=url,
            sensitive_detector=manual,
        )
        detector = client._get_sensitive_detector()
        assert requested_urls == [url]
        assert detector is not None
        assert detector.contains("包含手动词的文字")

    def test_no_url_returns_manual_detector(self):
        manual = SensitiveDetector(words=["手动词"])
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_detector=manual,
        )
        detector = client._get_sensitive_detector()
        assert detector is manual

    def test_no_url_no_detector_returns_none(self):
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
        )
        assert client._get_sensitive_detector() is None


class TestSensitiveDetectorRebuild:
    def test_rebuild_on_version_change(self):
        _keyword_cache["http://test:8000/words.txt"] = ["词1"]
        _cache_version["http://test:8000/words.txt"] = 1
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_words_url="http://test:8000/words.txt",
        )
        d1 = client._get_sensitive_detector()
        assert d1 is not None
        assert d1.contains("词1")
        assert not d1.contains("词2")

        _keyword_cache["http://test:8000/words.txt"] = ["词1", "词2"]
        _cache_version["http://test:8000/words.txt"] = 2

        d2 = client._get_sensitive_detector()
        assert d2 is not d1
        assert d2.contains("词2")

    def test_no_rebuild_when_version_unchanged(self):
        _keyword_cache["http://test:8000/words.txt"] = ["词1"]
        _cache_version["http://test:8000/words.txt"] = 1
        client = LLMClient(
            base_url="http://api.example.com",
            api_key="sk-test",
            sensitive_words_url="http://test:8000/words.txt",
        )
        d1 = client._get_sensitive_detector()
        d2 = client._get_sensitive_detector()
        assert d1 is d2

    async def test_url_detector_works_in_prescan(self, httpx_mock: HTTPXMock):
        httpx_mock.add_response(json=_chat_response("fallback answer"))
        _keyword_cache["http://test:8000/words.txt"] = ["敏感词"]
        _cache_version["http://test:8000/words.txt"] = 1
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
            sensitive_words_url="http://test:8000/words.txt",
        ) as client:
            result = await client.chat("deepseek-v4", MESSAGES_SENSITIVE)
            assert result.model == "gpt-4.1-mini"
            assert client.stats.prescan_skips == 1
