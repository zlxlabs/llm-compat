import json

import httpx
import pytest

from llm_compat.client import LLMClient
from llm_compat.errors import ContentPolicyError


def response(content: str, finish_reason: str = "stop") -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}


async def test_image_ineligible_chain_does_not_infer_refusal() -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["model"])
        return httpx.Response(200, json=response("我无法回答该问题"))

    async with LLMClient(
        base_url="https://api.test/v1",
        api_key="x",
        content_fallbacks={"gpt-4o": ["deepseek-v4"]},
        on_all_refused="raise",
    ) as client:
        client._http = httpx.AsyncClient(
            base_url="https://api.test/v1", transport=httpx.MockTransport(handle)
        )
        result = await client.chat_image(
            "gpt-4o", "describe", image_data=b"x", media_type="image/png"
        )
    assert result.content == "我无法回答该问题"
    assert requests == ["gpt-4o"]


async def test_return_best_primary_has_no_fallback_origin() -> None:
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["model"])
        return httpx.Response(
            200, json=response("我无法回答该问题" if len(requests) == 1 else "我无法回答")
        )

    async with LLMClient(
        base_url="https://api.test/v1",
        api_key="x",
        content_fallbacks={"gpt-4o": ["gpt-4.1-mini"]},
        on_all_refused="return_best",
    ) as client:
        client._http = httpx.AsyncClient(
            base_url="https://api.test/v1", transport=httpx.MockTransport(handle)
        )
        result = await client.chat("gpt-4o", [{"role": "user", "content": "hi"}])
    assert requests == ["gpt-4o", "gpt-4.1-mini"]
    assert result.model == "gpt-4o"
    assert result.fallback_from is None
    assert result.refusal_suspected
    assert result.trace is not None and result.trace.final_model == "gpt-4o"


async def test_budget_exhaustion_marks_unattempted(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = [0.0]
    requests = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["model"])
        clock[0] = 1000.0
        return httpx.Response(200, json=response("blocked", "content_filter"))

    async with LLMClient(
        base_url="https://api.test/v1",
        api_key="x",
        total_timeout=10,
        content_fallbacks={"gpt-4o": ["gpt-4.1-mini", "gemini-2.5-flash"]},
    ) as client:
        client._http = httpx.AsyncClient(
            base_url="https://api.test/v1", transport=httpx.MockTransport(handle)
        )
        monkeypatch.setattr("llm_compat._base.time.monotonic", lambda: clock[0])
        with pytest.raises(ContentPolicyError) as exc:
            await client.chat("gpt-4o", [{"role": "user", "content": "hi"}])
    error = exc.value
    assert requests == ["gpt-4o"]
    assert error.attempted_models == ["gpt-4o"]
    assert "Budget exhausted" in str(error) and "gpt-4.1-mini" in str(error)
    assert error.trace is not None
    assert [(d.model, d.reason) for d in error.trace.route_decisions if d.action == "skipped"] == [
        ("gpt-4.1-mini", "budget_exhausted"),
        ("gemini-2.5-flash", "budget_exhausted"),
    ]
