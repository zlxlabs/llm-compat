from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from llm_compat._collector import CollectorClient
from llm_compat.refusal import RefusalEvidence

from collector.app import create_app

_API_KEY = "contract-key"
_AUTH = {"Authorization": f"Bearer {_API_KEY}"}


def test_client_refusal_bytes_round_trip(tmp_path: Path) -> None:
    evidence = RefusalEvidence(
        is_refusal=True, layer="text_pattern", signal="pattern:example",
        matched_text="我无法回答", match_position=0, content_length=5,
    ).to_dict()
    emitted: list[httpx.Request] = []

    def capture(request: httpx.Request) -> httpx.Response:
        emitted.append(request)
        return httpx.Response(201)

    async def send() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as http:
            producer = CollectorClient("http://collector.test", project="contract", http=http)
            await producer.report_refusal(
                model="primary", provider="provider", request_id="req-1", input_text="请求",
                response_preview="我无法回答", message_count=4, has_images=True,
                detection_layer="text_pattern", http_status=200, finish_reason="stop",
                fallback_model="secondary", fallback_chain=[], evidence=evidence,
            )

    asyncio.run(send())
    request, = emitted
    assert (request.method, request.url.path) == ("POST", "/refusals")
    assert request.headers["content-type"] == "application/json"
    payload = json.loads(request.content)
    assert payload["evidence"] == evidence
    assert payload["fallback_chain"] == []

    db_path = str(tmp_path / "collector.db")
    with TestClient(create_app(db_path, api_key=_API_KEY)) as client:
        response = client.post(request.url.path, content=request.content, headers={
            "Content-Type": request.headers["content-type"],
            **_AUTH,
        })
        assert response.status_code == 201, response.text
        with closing(sqlite3.connect(db_path)) as db:
            db.row_factory = sqlite3.Row
            stored = dict(db.execute("SELECT * FROM refusals").fetchone())
        stored.pop("id")
        stored.pop("created_at")
        stored["evidence"] = json.loads(stored["evidence"])
        stored["fallback_chain"] = json.loads(stored["fallback_chain"])
        assert stored == payload

        stats = client.get("/stats")
        assert stats.status_code == 200
        assert stats.json()["recent_refusals"][0]["evidence"] == payload["evidence"]
        rejected = client.post(
            "/refusals", json={**payload, "unknown_field": "not stored"}, headers=_AUTH,
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"][0]["type"] == "extra_forbidden"
        assert client.get("/stats").json()["total_refusals"] == 1


def test_words_reject_unknown_field(tmp_path: Path) -> None:
    with TestClient(create_app(str(tmp_path / "collector.db"), api_key=_API_KEY)) as client:
        response = client.post(
            "/words", json={"word": "example", "unknown_field": 1}, headers=_AUTH,
        )
        assert response.status_code == 422
        assert response.json()["detail"][0]["type"] == "extra_forbidden"
        assert client.get("/words").json()["words"] == []
