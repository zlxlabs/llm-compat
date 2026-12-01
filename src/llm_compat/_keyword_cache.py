from __future__ import annotations

import logging
import threading
import time

import httpx

logger = logging.getLogger(__name__)

_keyword_cache: dict[str, list[str]] = {}
_cache_version: dict[str, int] = {}
_cache_lock = threading.Lock()
_polling_urls: set[str] = set()
_poll_thread_started = False
_POLL_INTERVAL = 300.0


def _parse_plain_text(text: str) -> list[str]:
    words: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            words.append(stripped)
    return words


def _fetch_words_from_url(url: str) -> list[str] | None:
    try:
        with httpx.Client(timeout=5.0) as http:
            resp = http.get(url)
            resp.raise_for_status()
            return _parse_plain_text(resp.text)
    except Exception as exc:
        reason = (
            exc.response.status_code if isinstance(exc, httpx.HTTPStatusError)
            else type(exc).__name__
        )
        logger.warning("Failed to fetch keywords from %s (%s)", url, reason)
        return None


def _refresh_url(url: str) -> None:
    words = _fetch_words_from_url(url)
    if words is not None:
        with _cache_lock:
            _keyword_cache[url] = words
            _cache_version[url] = _cache_version.get(url, 0) + 1


def _poll_loop() -> None:
    while True:
        time.sleep(_POLL_INTERVAL)
        for url in list(_polling_urls):
            _refresh_url(url)


def _ensure_polling() -> None:
    global _poll_thread_started
    if not _poll_thread_started:
        _poll_thread_started = True
        t = threading.Thread(target=_poll_loop, daemon=True)
        t.start()


def get_cache_version(url: str) -> int:
    with _cache_lock:
        return _cache_version.get(url, 0)


def get_cached_keywords(url: str) -> list[str]:
    with _cache_lock:
        cached = _keyword_cache.get(url)
    if cached is None:
        words = _fetch_words_from_url(url)
        with _cache_lock:
            if words is None:
                cached = _keyword_cache.setdefault(url, [])
            else:
                cached = _keyword_cache[url] = words
                _cache_version[url] = _cache_version.get(url, 0) + 1

    _polling_urls.add(url)
    _ensure_polling()
    return list(cached)
