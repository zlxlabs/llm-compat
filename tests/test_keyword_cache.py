from __future__ import annotations

import logging
from functools import partial

import httpx
import pytest

from llm_compat import _keyword_cache as keyword_cache
from llm_compat._keyword_cache import (
    _cache_version,
    _keyword_cache,
    _polling_urls,
    _refresh_url,
    get_cache_version,
    get_cached_keywords,
)

URL = "http://test:8000/words.txt"


@pytest.fixture(autouse=True)
def fetch_outcomes(monkeypatch):
    outcomes: list[httpx.Response | httpx.RequestError] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if not outcomes:
            pytest.fail(f"unexpected keyword fetch: {request.url}")
        outcome = outcomes.pop(0)
        if isinstance(outcome, httpx.RequestError):
            raise outcome
        return outcome

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=transport))
    monkeypatch.setattr(keyword_cache, "_ensure_polling", lambda: None)
    _keyword_cache.clear()
    _polling_urls.clear()
    _cache_version.clear()
    yield outcomes
    _keyword_cache.clear()
    _polling_urls.clear()
    _cache_version.clear()
    assert not outcomes, "expected keyword fetches did not occur"


class TestPlainTextParsing:
    def test_basic_words(self, fetch_outcomes):
        fetch_outcomes.append(httpx.Response(200, text="词1\n词2\n词3\n"))
        assert get_cached_keywords(URL) == ["词1", "词2", "词3"]

    def test_comments_and_empty_lines(self, fetch_outcomes):
        text = "# 这是注释\n词1\n\n# 另一个注释\n词2\n  \n词3\n"
        fetch_outcomes.append(httpx.Response(200, text=text))
        assert get_cached_keywords(URL) == ["词1", "词2", "词3"]

    def test_strips_whitespace(self, fetch_outcomes):
        fetch_outcomes.append(httpx.Response(200, text="  词1  \n\t词2\t\n"))
        assert get_cached_keywords(URL) == ["词1", "词2"]

    def test_empty_response(self, fetch_outcomes):
        fetch_outcomes.append(httpx.Response(200, text=""))
        assert get_cached_keywords(URL) == []

    def test_only_comments(self, fetch_outcomes):
        fetch_outcomes.append(httpx.Response(200, text="# comment1\n# comment2\n"))
        assert get_cached_keywords(URL) == []


class TestCaching:
    def test_first_call_fetches_and_caches(self, fetch_outcomes):
        fetch_outcomes.append(httpx.Response(200, text="词1\n词2\n"))
        result = get_cached_keywords(URL)
        assert "词1" in result
        assert "词2" in result

    def test_second_call_uses_cache_no_fetch(self):
        _keyword_cache[URL] = ["cached"]
        assert get_cached_keywords(URL) == ["cached"]

    def test_fetch_failure_returns_empty_on_cold_start(self, fetch_outcomes):
        fetch_outcomes.append(httpx.ConnectError("connection refused"))
        assert get_cached_keywords(URL) == []

    def test_fetch_failure_returns_stale_cache(self, fetch_outcomes):
        _keyword_cache[URL] = ["旧词"]
        fetch_outcomes.append(httpx.ReadTimeout("timeout"))
        _refresh_url(URL)
        assert _keyword_cache[URL] == ["旧词"]

    def test_non_2xx_on_cold_start_returns_empty_without_version(self, fetch_outcomes, caplog):
        fetch_outcomes.append(httpx.Response(503, text="Service Unavailable"))
        assert get_cached_keywords(URL) == []
        assert get_cache_version(URL) == 0
        assert URL in _polling_urls
        warning = f"Failed to fetch keywords from {URL} (503)"
        assert caplog.record_tuples == [(keyword_cache.__name__, logging.WARNING, warning)]

    def test_registers_url_for_polling(self):
        _keyword_cache[URL] = ["x"]
        get_cached_keywords(URL)
        assert URL in _polling_urls

    def test_multiple_urls_cached_independently(self):
        _keyword_cache["http://a:8000/words"] = ["词A"]
        _keyword_cache["http://b:8000/words"] = ["词B"]
        assert get_cached_keywords("http://a:8000/words") == ["词A"]
        assert get_cached_keywords("http://b:8000/words") == ["词B"]


class TestCacheVersion:
    def test_initial_version_is_zero(self):
        assert get_cache_version(URL) == 0

    def test_version_increments_on_refresh(self, fetch_outcomes):
        fetch_outcomes.extend([httpx.Response(200, text="词1\n"), httpx.Response(200, text="")])
        _refresh_url(URL)
        assert get_cached_keywords(URL) == ["词1"]
        assert get_cache_version(URL) == 1
        _refresh_url(URL)
        assert get_cached_keywords(URL) == []
        assert get_cache_version(URL) == 2

    def test_version_unchanged_on_refresh_failure(self, fetch_outcomes):
        _keyword_cache[URL] = ["旧词"]
        _cache_version[URL] = 1
        fetch_outcomes.append(httpx.ReadTimeout("timeout"))
        _refresh_url(URL)
        assert get_cache_version(URL) == 1

    @pytest.mark.parametrize("status", [302, 401, 404, 503])
    def test_non_2xx_refresh_keeps_words_and_version(self, fetch_outcomes, caplog, status):
        fetch_outcomes.extend([
            httpx.Response(200, text="known-word\n"),
            httpx.Response(status, text="Service Unavailable"),
        ])
        assert get_cached_keywords(URL) == ["known-word"]
        assert get_cache_version(URL) == 1
        _refresh_url(URL)
        assert get_cached_keywords(URL) == ["known-word"]
        assert get_cache_version(URL) == 1
        warning = f"Failed to fetch keywords from {URL} ({status})"
        assert caplog.record_tuples == [(keyword_cache.__name__, logging.WARNING, warning)]

    def test_first_fetch_sets_version(self, fetch_outcomes):
        fetch_outcomes.append(httpx.Response(200, text="词1\n"))
        get_cached_keywords(URL)
        assert get_cache_version(URL) == 1
