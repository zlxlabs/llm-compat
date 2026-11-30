from __future__ import annotations

import json
import logging
from functools import partial

import httpx
import pytest

from llm_compat._collector import CollectorClient
from llm_compat.refusal import RefusalEvidence


class TestReportRefusal:
    @pytest.mark.asyncio
    async def test_report_success(self, monkeypatch, caplog):
        requests: list[httpx.Request] = []

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(201)

        transport = httpx.MockTransport(handle)
        monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
        client = CollectorClient(
            url="http://collector.test/",
            project="test-project",
            api_key="test-key",
        )
        try:
            await client.report_refusal(
                model="deepseek-v4",
                provider="deepseek",
                detection_layer="http_error",
                http_status=500,
                input_text="这是测试内容，前200字会被截取",
                response_preview="sensitive_words_detected",
                evidence=RefusalEvidence(
                    True, "structured_signal", signal="finish_reason=content_filter"
                ).to_dict(),
            )
        finally:
            await client.close()

        (request,) = requests
        assert request.method == "POST"
        assert str(request.url) == "http://collector.test/refusals"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content) == {
            "model": "deepseek-v4",
            "provider": "deepseek",
            "source_project": "test-project",
            "request_id": "",
            "input_preview": "这是测试内容，前200字会被截取",
            "response_preview": "sensitive_words_detected",
            "message_count": 0,
            "has_images": False,
            "detection_layer": "http_error",
            "http_status": 500,
            "finish_reason": None,
            "fallback_model": None,
            "fallback_chain": None,
            "evidence": {
                "is_refusal": True,
                "layer": "structured_signal",
                "signal": "finish_reason=content_filter",
                "matched_text": "",
                "match_position": -1,
                "content_length": 0,
                "finish_reason": None,
            },
        }
        assert caplog.record_tuples == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [302, 401, 422, 500, None], ids=[
        "302", "401", "422", "500", "connect-error",
    ])
    async def test_report_failure_warns_and_discards(self, status, caplog, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        attempts = 0

        def handle(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if status is None:
                raise httpx.ConnectError("private response detail", request=request)
            return httpx.Response(status, text="private response detail")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
            client = CollectorClient(url="http://collector.test", http=http)
            await client.report_refusal(
                model="deepseek-v4",
                input_text="private prompt",
                response_preview="private preview",
            )

        assert attempts == 1
        reason = "ConnectError" if status is None else status
        assert caplog.record_tuples == [
            ("llm_compat._collector", logging.WARNING, f"collector report failed ({reason})"),
        ]
        assert "private" not in caplog.text
        assert list(tmp_path.iterdir()) == []


class TestExtractPreview:
    def test_extract_text_messages(self):
        client = CollectorClient(url="http://localhost:8234", preview_length=20)
        messages = [
            {"role": "user", "content": "这是一段很长的测试文本内容"},
        ]
        preview = client.extract_preview(messages)
        assert len(preview) <= 20
        assert preview.startswith("这是一段")

    def test_extract_multimodal_messages(self):
        client = CollectorClient(url="http://localhost:8234", preview_length=15)
        messages = [
            {"role": "user", "content": [
                {"type": "text", "text": "描述这张图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                {"type": "text", "text": "简明扼要"},
            ]},
            {"role": "user", "content": "不要提及其他内容"},
        ]
        assert client.extract_preview(messages) == "描述这张图 简明扼要 不要提及"
