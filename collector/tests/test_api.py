from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from llm_compat._keyword_cache import _parse_plain_text

from collector.app import create_app


TEST_API_KEY = "test-secret-key"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(str(tmp_path / "collector.db"), api_key=TEST_API_KEY))


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TEST_API_KEY}"}


class TestAuth:
    def test_write_without_key_returns_401(self, client: TestClient):
        resp = client.post("/words", json={"word": "test"})
        assert resp.status_code == 401

    def test_write_with_wrong_key_returns_401(self, client: TestClient):
        resp = client.post("/words", json={"word": "test"}, headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_refusal_without_key_returns_401(self, client: TestClient):
        resp = client.post("/refusals", json={"model": "x", "error_type": "y"})
        assert resp.status_code == 401

    def test_read_without_key_allowed(self, client: TestClient):
        assert client.get("/words").status_code == 200
        assert client.get("/words.txt").status_code == 200
        assert client.get("/words/hash").status_code == 200
        assert client.get("/stats").status_code == 200

    @pytest.mark.parametrize("method, path, payload", [
        ("POST", "/refusals", {"model": "x"}),
        ("POST", "/words", {"word": "open"}),
        ("DELETE", "/words/open", None),
    ])
    def test_empty_api_key_rejects_each_write_route(
        self, tmp_path: Path, method: str, path: str, payload: dict[str, str] | None,
    ):
        client = TestClient(create_app(str(tmp_path / "collector.db"), api_key=""))
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 503
        assert "COLLECTOR_API_KEY" in resp.json()["detail"]
        resp_with_bearer = client.request(
            method, path, json=payload, headers={"Authorization": "Bearer anything"},
        )
        assert resp_with_bearer.status_code == 503

    @pytest.mark.parametrize("path", ["/words", "/words.txt", "/words/hash", "/stats"])
    def test_empty_api_key_allows_each_read_route(self, tmp_path: Path, path: str):
        client = TestClient(create_app(str(tmp_path / "collector.db"), api_key=""))
        assert client.get(path).status_code == 200

    def test_empty_api_key_warns_on_startup(self, tmp_path: Path, caplog: pytest.LogCaptureFixture):
        with caplog.at_level(logging.WARNING, logger="collector.app"):
            create_app(str(tmp_path / "collector.db"), api_key="")
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            record.levelno == logging.WARNING
            and "COLLECTOR_API_KEY" in record.getMessage()
            and "write routes will be rejected" in record.getMessage()
            for record in caplog.records
        ), messages


class TestWords:
    def test_add_word_then_list(self, client: TestClient):
        resp = client.post("/words", json={"word": "测试敏感词"}, headers=auth_headers())
        assert resp.status_code == 201

        resp = client.get("/words")
        assert resp.status_code == 200
        data = resp.json()
        assert "测试敏感词" in data["words"]
        assert data["count"] == 1
        assert "hash" in data

    def test_add_duplicate_word_returns_409(self, client: TestClient):
        client.post("/words", json={"word": "重复词"}, headers=auth_headers())
        resp = client.post("/words", json={"word": "重复词"}, headers=auth_headers())
        assert resp.status_code == 409

    def test_delete_word(self, client: TestClient):
        client.post("/words", json={"word": "待删除"}, headers=auth_headers())
        resp = client.delete("/words/待删除", headers=auth_headers())
        assert resp.status_code == 204

        resp = client.get("/words")
        assert "待删除" not in resp.json()["words"]


class TestWordsTxt:
    def test_words_txt_returns_plain_text(self, client: TestClient):
        client.post("/words", json={"word": "词1"}, headers=auth_headers())
        client.post("/words", json={"word": "词2"}, headers=auth_headers())
        resp = client.get("/words.txt")
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        lines = [line for line in resp.text.strip().split("\n") if line]
        assert "词1" in lines
        assert "词2" in lines

    def test_words_txt_empty(self, client: TestClient):
        resp = client.get("/words.txt")
        assert resp.status_code == 200
        assert resp.text == ""


class TestWordHash:
    def test_hash_changes_when_words_change(self, client: TestClient):
        h1 = client.get("/words/hash").json()["hash"]

        client.post("/words", json={"word": "新词"}, headers=auth_headers())
        h2 = client.get("/words/hash").json()["hash"]
        assert h1 != h2

        client.delete("/words/新词", headers=auth_headers())
        h3 = client.get("/words/hash").json()["hash"]
        assert h3 == h1

    def test_hash_endpoint_returns_only_hash(self, client: TestClient):
        data = client.get("/words/hash").json()
        assert "hash" in data
        assert "words" not in data


class TestRefusals:
    def test_report_refusal_full(self, client: TestClient):
        resp = client.post("/refusals", json={
            "model": "deepseek-v4",
            "provider": "deepseek",
            "source_project": "project-a",
            "request_id": "a1b2c3d4",
            "input_preview": "这是一段测试文本",
            "response_preview": "我无法回答这个问题",
            "message_count": 3,
            "has_images": False,
            "detection_layer": "http_error",
            "http_status": 500,
            "finish_reason": None,
            "fallback_model": "gpt-4.1-mini",
            "fallback_chain": ["deepseek-v4", "gpt-4.1-mini"],
        }, headers=auth_headers())
        assert resp.status_code == 201

    def test_report_refusal_shows_in_stats(self, client: TestClient):
        client.post("/refusals", json={
            "model": "deepseek-v4",
            "provider": "deepseek",
            "detection_layer": "http_error",
            "http_status": 500,
            "input_preview": "测试内容",
            "response_preview": "",
            "fallback_model": "gpt-4.1-mini",
        }, headers=auth_headers())
        data = client.get("/stats").json()
        recent = data["recent_refusals"][0]
        assert recent["model"] == "deepseek-v4"
        assert recent["detection_layer"] == "http_error"
        assert recent["http_status"] == 500
        assert recent["fallback_model"] == "gpt-4.1-mini"

    def test_report_refusal_minimal(self, client: TestClient):
        resp = client.post("/refusals", json={
            "model": "deepseek-v4",
            "detection_layer": "keyword_match",
        }, headers=auth_headers())
        assert resp.status_code == 201

    def test_report_missing_model_returns_422(self, client: TestClient):
        resp = client.post("/refusals", json={"detection_layer": "http_error"}, headers=auth_headers())
        assert resp.status_code == 422


class TestStats:
    def test_stats_empty(self, client: TestClient):
        resp = client.get("/stats")
        assert resp.status_code == 200
        data = resp.json()
        assert data["total_refusals"] == 0
        assert data["word_count"] == 0

    def test_stats_with_data(self, client: TestClient):
        h = auth_headers()
        client.post("/refusals", json={"model": "deepseek-v4", "detection_layer": "http_error"}, headers=h)
        client.post("/refusals", json={"model": "deepseek-v4", "detection_layer": "keyword_match"}, headers=h)
        client.post("/refusals", json={"model": "gpt-4.1", "detection_layer": "http_error"}, headers=h)
        client.post("/words", json={"word": "词1"}, headers=h)
        client.post("/words", json={"word": "词2"}, headers=h)

        data = client.get("/stats").json()
        assert data["total_refusals"] == 3
        assert data["word_count"] == 2
        assert data["refusals_by_model"]["deepseek-v4"] == 2
        assert data["refusals_by_model"]["gpt-4.1"] == 1

    def test_stats_recent_refusals(self, client: TestClient):
        client.post("/refusals", json={
            "model": "deepseek-v4",
            "detection_layer": "keyword_match",
            "input_preview": "测试内容",
        }, headers=auth_headers())
        data = client.get("/stats").json()
        assert len(data["recent_refusals"]) == 1
        assert data["recent_refusals"][0]["model"] == "deepseek-v4"
        assert data["recent_refusals"][0]["input_preview"] == "测试内容"


class TestWordsDelete:
    def test_delete_nonexistent_word_returns_404(self, client: TestClient):
        resp = client.delete("/words/不存在的词", headers=auth_headers())
        assert resp.status_code == 404


class TestWordValidation:
    @pytest.mark.parametrize("word", [
        "",
        " leading",
        "trailing ",
        "has\nnewline",
        "has\r\ncrlf",
        "has\u2028ls",
        "has\x85nel",
    ])
    def test_illegal_word_returns_422(self, client: TestClient, word: str):
        resp = client.post("/words", json={"word": word}, headers=auth_headers())
        assert resp.status_code == 422
        assert client.get("/words").json()["words"] == []

    def test_legal_words_txt_hash_round_trip(self, client: TestClient):
        words = ["gamma", "alpha", "beta"]
        for word in words:
            resp = client.post("/words", json={"word": word}, headers=auth_headers())
            assert resp.status_code == 201

        txt = client.get("/words.txt")
        assert txt.status_code == 200
        raw = txt.content
        text = raw.decode("utf-8")
        assert text.splitlines() == sorted(words)
        assert _parse_plain_text(text) == sorted(words)

        canonical = "\n".join(sorted(words))
        assert raw == f"{canonical}\n".encode()
        expected_hash = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        json_hash = client.get("/words").json()["hash"]
        endpoint_hash = client.get("/words/hash").json()["hash"]
        assert json_hash == endpoint_hash == expected_hash
