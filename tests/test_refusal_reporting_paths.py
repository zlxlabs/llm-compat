"""Call-scoped refusal evidence and INFO-log hygiene."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from pytest_httpx import HTTPXMock

from llm_compat.client import LLMClient
from llm_compat.errors import ContentPolicyError
from llm_compat.sync import SyncLLMClient


class TagResult(BaseModel):
    tags: list[str]


SECRET_PROMPT = "SECRET_PROMPT_BODY_9f3a_do_not_log"
SECRET_RESPONSE = "SECRET_RESPONSE_BODY_9f3a_do_not_log"
MESSAGES = [{"role": "user", "content": SECRET_PROMPT}]
SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "llm_compat"


def _chat_response(content: str, *, finish_reason: str = "stop") -> dict:
    return {
        "id": "chatcmpl-123",
        "object": "chat.completion",
        "model": "test-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
    }


def _content_filter_response(content: str = SECRET_RESPONSE) -> dict:
    return _chat_response(content, finish_reason="content_filter")


# --- source-level lock: no instance-scoped pending report ------------------


class TestNoSharedRefusalState:
    def test_pending_refusal_report_absent_from_src(self) -> None:
        hits: list[str] = []
        for path in SRC_ROOT.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "_pending_refusal_report" in text:
                hits.append(str(path.relative_to(SRC_ROOT.parent.parent)))
        assert hits == [], f"cross-call field still present: {hits}"

    def test_base_client_has_no_pending_refusal_attribute(self) -> None:
        client = LLMClient(base_url="https://api.test.com/v1", api_key="sk-test")
        assert not hasattr(client, "_pending_refusal_report")


# --- refusal evidence on chat / chat_json / chat_image ---------------------


class TestRefusalEvidencePaths:
    @pytest.mark.parametrize("method", ["chat", "chat_json"])
    async def test_all_refused_preserves_evidence(
        self, httpx_mock: HTTPXMock, method: str
    ) -> None:
        httpx_mock.add_response(json=_content_filter_response("filtered-a"))
        httpx_mock.add_response(json=_content_filter_response("filtered-b"))
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
        ) as client:
            with pytest.raises(ContentPolicyError) as exc_info:
                if method == "chat":
                    await client.chat("deepseek-v4", MESSAGES)
                else:
                    await client.chat_json("deepseek-v4", MESSAGES, schema=TagResult)

        assert exc_info.value.evidence is not None
        assert exc_info.value.evidence.layer == "structured_signal"
        assert exc_info.value.attempt_layers == {
            "deepseek-v4": "structured_signal",
            "gpt-4.1-mini": "structured_signal",
        }

    async def test_http_content_policy_preserves_http_error_layer(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            status_code=400,
            json={"error": {"message": "content_policy_violation"}},
        )
        async with LLMClient(
            base_url="https://api.test.com/v1", api_key="sk-test", max_retries=0
        ) as client:
            with pytest.raises(ContentPolicyError) as exc_info:
                await client.chat("gpt-4o", MESSAGES)
        assert exc_info.value.evidence is not None
        assert exc_info.value.evidence.layer == "http_error"
        assert exc_info.value.http_status == 400

    async def test_refusal_preserves_evidence_without_extra_error(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json=_content_filter_response())
        httpx_mock.add_response(json=_content_filter_response())
        async with LLMClient(
            base_url="https://api.test.com/v1",
            api_key="sk-test",
            content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
        ) as client:
            with pytest.raises(ContentPolicyError) as exc_info:
                await client.chat_json("deepseek-v4", MESSAGES, schema=TagResult)
        err = exc_info.value
        assert err.evidence is not None
        assert err.evidence.layer == "structured_signal"
        assert err.attempt_layers == {
            "deepseek-v4": "structured_signal",
            "gpt-4.1-mini": "structured_signal",
        }

    async def test_chat_image_refusal_preserves_evidence(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(json=_content_filter_response())
        async with LLMClient(base_url="https://api.test.com/v1", api_key="sk-test") as client:
            with pytest.raises(ContentPolicyError) as exc_info:
                await client.chat_image(
                    "gpt-4o", SECRET_PROMPT, image_data=b"abc", media_type="image/png",
                )
        assert exc_info.value.evidence is not None
        assert exc_info.value.evidence.layer == "structured_signal"


# --- concurrent calls must not swap evidence --------------------------


class TestConcurrentRefusalIsolation:
    async def test_concurrent_refusals_keep_own_model_and_layer(
        self, httpx_mock: HTTPXMock
    ) -> None:
        expected: dict[str, str] = {
            "gpt-4o-slot-0": "structured_signal",
            "gpt-4o-slot-1": "http_error",
            "gpt-4o-slot-2": "structured_signal",
            "gpt-4o-slot-3": "http_error",
        }

        def callback(request: httpx.Request) -> httpx.Response:
            payload = json.loads(request.content)
            model = payload["model"]
            layer = expected[model]
            if layer == "http_error":
                return httpx.Response(
                    400,
                    json={"error": {"message": "content_policy_violation"}},
                )
            return httpx.Response(200, json=_content_filter_response(f"refused-{model}"))

        httpx_mock.add_callback(callback, is_reusable=True)

        async with LLMClient(
            base_url="https://api.test.com/v1", api_key="sk-test", max_retries=0
        ) as client:
            real_request = client._request

            async def delayed_request(payload: dict[str, Any]) -> dict[str, Any]:
                await asyncio.sleep(0.02)
                return await real_request(payload)

            client._request = delayed_request  # type: ignore[method-assign]

            async def one(model: str) -> ContentPolicyError:
                with pytest.raises(ContentPolicyError) as exc_info:
                    await client.chat(
                        model,
                        [{"role": "user", "content": f"prompt-for-{model}"}],
                    )
                return exc_info.value

            errors = await asyncio.gather(*[one(model) for model in expected])

        for model, error in zip(expected, errors, strict=True):
            assert error.evidence is not None
            assert error.evidence.layer == expected[model]
            assert error.attempt_layers == {model: expected[model]}


# --- SyncLLMClient refusal evidence ---------------------------------------


class TestSyncRefusalEvidence:
    def test_sync_refusal_preserves_evidence(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_content_filter_response())
        with SyncLLMClient(base_url="https://api.test.com/v1", api_key="sk-test") as client:
            with pytest.raises(ContentPolicyError) as exc_info:
                client.chat("gpt-4o", MESSAGES)
            assert exc_info.value.evidence is not None
            assert not hasattr(client, "_pending_refusal_report")


# --- INFO logs must not contain prompt/response bodies ---------------------


class TestInfoLogHygiene:
    async def test_info_logs_omit_prompt_and_response_bodies(
        self, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        httpx_mock.add_response(json=_content_filter_response())
        httpx_mock.add_response(json=_content_filter_response())
        with caplog.at_level("INFO"):
            async with LLMClient(
                base_url="https://api.test.com/v1",
                api_key="sk-test",
                content_fallbacks={"deepseek-*": ["gpt-4.1-mini"]},
            ) as client:
                with pytest.raises(ContentPolicyError):
                    await client.chat_json("deepseek-v4", MESSAGES, schema=TagResult)
        info_text = "\n".join(
            record.getMessage() for record in caplog.records if record.levelname == "INFO"
        )
        assert SECRET_PROMPT not in info_text
        assert SECRET_RESPONSE not in info_text
