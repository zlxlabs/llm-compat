from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class CollectorClient:
    def __init__(
        self,
        url: str,
        project: str = "",
        preview_length: int = 200,
        api_key: str = "",
        http: Any = None,
    ) -> None:
        self._url = url.rstrip("/")
        self._project = project
        self._preview_length = preview_length
        self._api_key = api_key
        self._http = http
        self._own_http: httpx.AsyncClient | None = None

    def _auth_headers(self) -> dict[str, str]:
        if self._api_key:
            return {"Authorization": f"Bearer {self._api_key}"}
        return {}

    def _get_http(self) -> Any:
        if self._http is not None:
            return self._http
        if self._own_http is None:
            self._own_http = httpx.AsyncClient(
                base_url=self._url, timeout=5.0, headers=self._auth_headers(),
            )
        return self._own_http

    async def report_refusal(
        self,
        *,
        model: str,
        provider: str = "",
        request_id: str = "",
        input_text: str = "",
        response_preview: str = "",
        message_count: int = 0,
        has_images: bool = False,
        detection_layer: str = "",
        http_status: int | None = None,
        finish_reason: str | None = None,
        fallback_model: str | None = None,
        fallback_chain: list[str] | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> None:
        body: dict[str, Any] = {
            "model": model,
            "provider": provider,
            "source_project": self._project,
            "request_id": request_id,
            "input_preview": input_text[: self._preview_length],
            "response_preview": response_preview[: self._preview_length],
            "message_count": message_count,
            "has_images": has_images,
            "detection_layer": detection_layer,
            "http_status": http_status,
            "finish_reason": finish_reason,
            "fallback_model": fallback_model,
            "fallback_chain": fallback_chain,
            "evidence": evidence,
        }
        try:
            http = self._get_http()
            resp = await http.post(f"{self._url}/refusals", json=body)
            resp.raise_for_status()
        except Exception as exc:
            # Best-effort telemetry: isolate failures from the chat result.
            reason = (
                exc.response.status_code if isinstance(exc, httpx.HTTPStatusError)
                else type(exc).__name__
            )
            logger.warning("collector report failed (%s)", reason)

    def extract_preview(self, messages: list[dict[str, Any]]) -> str:
        parts: list[str] = []
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "text":
                        parts.append(item.get("text", ""))
        full = " ".join(parts)
        return full[: self._preview_length]

    async def close(self) -> None:
        if self._own_http is not None:
            await self._own_http.aclose()
            self._own_http = None
