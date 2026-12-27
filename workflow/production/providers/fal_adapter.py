"""fal.ai Queue API helper (HTTP/SDK-ready; uses ``FAL_KEY``; never embed secrets)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .constants import FAL_QUEUE_BASE


class FalValidationError(ValueError):
    """422 or other client-side validation failure from fal.ai (no retry)."""


class FalQueueError(RuntimeError):
    """Transient or terminal queue failure."""


@dataclass
class FalQueueAdapter:
    """Minimal Queue API client for MCP-backed or scripted production runs."""

    api_key: str | None = None
    base_url: str = FAL_QUEUE_BASE
    max_5xx_retries: int = 3
    retry_backoff_sec: float = 1.0

    def _resolved_key(self) -> str:
        key = self.api_key or os.environ.get("FAL_KEY")
        if not key:
            raise FalQueueError(
                "FAL_KEY is not set; configure fal.ai credentials before calling the Queue API"
            )
        return key

    def _request(
        self,
        method: str,
        url: str,
        *,
        body: dict[str, Any] | None = None,
        retry_5xx: bool = True,
    ) -> tuple[int, dict[str, Any] | list[Any] | None]:
        data = None
        headers = {
            "Authorization": f"Key {self._resolved_key()}",
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        attempt = 0
        while True:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    status = resp.status
                    raw = resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                status = exc.code
                raw = exc.read().decode("utf-8", errors="replace")
                if status == 422:
                    raise FalValidationError(raw or "fal.ai returned HTTP 422 validation error") from exc
                if retry_5xx and status >= 500 and attempt < self.max_5xx_retries:
                    attempt += 1
                    time.sleep(self.retry_backoff_sec * attempt)
                    continue
                raise FalQueueError(f"fal.ai HTTP {status}: {raw}") from exc
            except urllib.error.URLError as exc:
                if retry_5xx and attempt < self.max_5xx_retries:
                    attempt += 1
                    time.sleep(self.retry_backoff_sec * attempt)
                    continue
                raise FalQueueError(f"fal.ai network error: {exc}") from exc

            if raw:
                try:
                    parsed: dict[str, Any] | list[Any] | None = json.loads(raw)
                except json.JSONDecodeError:
                    parsed = None
            else:
                parsed = None
            return status, parsed

    @staticmethod
    def validate_i2v_input(
        *,
        prompt: str,
        image_url: str,
        duration_sec: float,
        resolution: str,
    ) -> None:
        """Pre-flight guard before a billable Queue submit (422 avoidance)."""
        if not (prompt or "").strip():
            raise FalValidationError("prompt must be non-empty")
        if not (image_url or "").strip():
            raise FalValidationError("image_url must be non-empty")
        if duration_sec < 3 or duration_sec > 20:
            raise FalValidationError("duration_sec must be between 3 and 20 for Kling 4.0 Flash")
        if resolution != "720p":
            raise FalValidationError("resolution must be 720p for the canonical Kling 4.0 Flash preset")

    def submit(self, endpoint_id: str, input_payload: dict[str, Any]) -> dict[str, Any]:
        """POST ``/fal-ai/{endpoint}`` (queue submit). Returns parsed JSON body."""
        endpoint = endpoint_id.strip().lstrip("/")
        url = f"{self.base_url.rstrip('/')}/{endpoint}"
        _status, parsed = self._request("POST", url, body=input_payload)
        if not isinstance(parsed, dict):
            raise FalQueueError(f"unexpected submit response for {endpoint_id!r}")
        return parsed

    def status(self, endpoint_id: str, request_id: str) -> dict[str, Any]:
        endpoint = endpoint_id.strip().lstrip("/")
        url = f"{self.base_url.rstrip('/')}/{endpoint}/requests/{request_id}/status"
        _status, parsed = self._request("GET", url, retry_5xx=True)
        if not isinstance(parsed, dict):
            raise FalQueueError(f"unexpected status response for {request_id!r}")
        return parsed

    def result(self, endpoint_id: str, request_id: str) -> dict[str, Any]:
        endpoint = endpoint_id.strip().lstrip("/")
        url = f"{self.base_url.rstrip('/')}/{endpoint}/requests/{request_id}"
        _status, parsed = self._request("GET", url, retry_5xx=True)
        if not isinstance(parsed, dict):
            raise FalQueueError(f"unexpected result response for {request_id!r}")
        return parsed