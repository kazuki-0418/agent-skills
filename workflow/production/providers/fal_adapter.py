"""fal.ai Queue API helper (HTTP/SDK-ready; uses ``FAL_KEY``; never embed secrets)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

from .constants import FAL_I2V_MAX_DURATION_SEC, FAL_I2V_MIN_DURATION_SEC, FAL_QUEUE_BASE


class FalValidationError(ValueError):
    """422 or other client-side validation failure from fal.ai (no retry)."""


class FalQueueError(RuntimeError):
    """Transient or terminal queue failure."""


@dataclass(frozen=True)
class FalSubmitResponse:
    """Parsed queue submit body plus polling URLs when returned by fal.ai."""

    request_id: str | None
    status_url: str | None
    response_url: str | None
    raw: dict[str, Any]


def queue_app_path(endpoint_id: str) -> str:
    """First two path segments (``owner/app``) for queue status/result fallbacks."""
    parts = [p for p in endpoint_id.strip().strip("/").split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return "/".join(parts)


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
        retry_url_errors: bool = True,
    ) -> tuple[int, dict[str, Any] | list[Any] | None, dict[str, str]]:
        data = None
        headers: dict[str, str] = {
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
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            except urllib.error.HTTPError as exc:
                status = exc.code
                raw = exc.read().decode("utf-8", errors="replace")
                resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
                if status == 422:
                    raise FalValidationError(raw or "fal.ai returned HTTP 422 validation error") from exc
                if method == "GET" and status == 429 and retry_5xx and attempt < self.max_5xx_retries:
                    attempt += 1
                    delay = self._retry_after_seconds(resp_headers, attempt)
                    time.sleep(delay)
                    continue
                if retry_5xx and status >= 500 and attempt < self.max_5xx_retries:
                    attempt += 1
                    time.sleep(self.retry_backoff_sec * attempt)
                    continue
                raise FalQueueError(f"fal.ai HTTP {status}: {raw}") from exc
            except urllib.error.URLError as exc:
                if retry_url_errors and attempt < self.max_5xx_retries:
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
            return status, parsed, resp_headers

    @staticmethod
    def _retry_after_seconds(headers: dict[str, str], attempt: int) -> float:
        raw = headers.get("retry-after")
        if raw:
            try:
                return max(float(raw), 0.0)
            except ValueError:
                pass
        return 1.0 * attempt

    @staticmethod
    def _coerce_duration_int(duration_sec: int | float | Any) -> int:
        if isinstance(duration_sec, bool):
            raise FalValidationError("duration must be an integer 3..20, not a boolean")
        if isinstance(duration_sec, int):
            duration = duration_sec
        elif isinstance(duration_sec, float):
            if not duration_sec.is_integer():
                raise FalValidationError("duration must be a whole number of seconds (3..20)")
            duration = int(duration_sec)
        else:
            raise FalValidationError("duration must be an integer 3..20")
        if duration < FAL_I2V_MIN_DURATION_SEC or duration > FAL_I2V_MAX_DURATION_SEC:
            raise FalValidationError(
                f"duration must be between {FAL_I2V_MIN_DURATION_SEC} and {FAL_I2V_MAX_DURATION_SEC} "
                "for Kling 4.0 Flash"
            )
        return duration

    @staticmethod
    def validate_i2v_input(
        *,
        prompt: str,
        start_image_url: str | None = None,
        image_url: str | None = None,
        duration_sec: int | float,
        resolution: str,
    ) -> dict[str, Any]:
        """Pre-flight guard before a billable Queue submit (422 avoidance).

        Returns normalized payload fragment (``start_image_url``, integer ``duration``).
        """
        if not (prompt or "").strip():
            raise FalValidationError("prompt must be non-empty")
        still = (start_image_url or image_url or "").strip()
        if not still:
            raise FalValidationError("start_image_url must be non-empty")
        duration = FalQueueAdapter._coerce_duration_int(duration_sec)
        if resolution != "720p":
            raise FalValidationError("resolution must be 720p for the canonical Kling 4.0 Flash preset")
        return {"prompt": prompt.strip(), "start_image_url": still, "duration": duration}

    def submit(self, endpoint_id: str, input_payload: dict[str, Any]) -> FalSubmitResponse:
        """POST ``https://queue.fal.run/{endpoint_id}`` (full model path).

        Does not retry POST on 5xx/timeout after send (avoids duplicate queue jobs).
        """
        endpoint = endpoint_id.strip().lstrip("/")
        url = f"{self.base_url.rstrip('/')}/{endpoint}"
        _status, parsed, _hdrs = self._request(
            "POST",
            url,
            body=input_payload,
            retry_5xx=False,
            retry_url_errors=False,
        )
        if not isinstance(parsed, dict):
            raise FalQueueError(f"unexpected submit response for {endpoint_id!r}")
        request_id = parsed.get("request_id")
        if request_id is not None:
            request_id = str(request_id)
        status_url = parsed.get("status_url")
        response_url = parsed.get("response_url")
        return FalSubmitResponse(
            request_id=request_id,
            status_url=str(status_url) if status_url else None,
            response_url=str(response_url) if response_url else None,
            raw=parsed,
        )

    def submit_i2v(
        self,
        endpoint_id: str,
        *,
        prompt: str,
        start_image_url: str | None = None,
        image_url: str | None = None,
        duration_sec: int | float,
        resolution: str = "720p",
        extra: dict[str, Any] | None = None,
    ) -> FalSubmitResponse:
        fragment = self.validate_i2v_input(
            prompt=prompt,
            start_image_url=start_image_url,
            image_url=image_url,
            duration_sec=duration_sec,
            resolution=resolution,
        )
        # Validated fields must win over caller ``extra`` (422 guards cannot be bypassed).
        payload = {**(extra or {}), **fragment}
        return self.submit(endpoint_id, payload)

    def _fallback_status_url(self, endpoint_id: str, request_id: str) -> str:
        app = queue_app_path(endpoint_id)
        return urljoin(f"{self.base_url.rstrip('/')}/", f"{app}/requests/{request_id}/status")

    def _fallback_response_url(self, endpoint_id: str, request_id: str) -> str:
        app = queue_app_path(endpoint_id)
        return urljoin(f"{self.base_url.rstrip('/')}/", f"{app}/requests/{request_id}")

    def status(
        self,
        endpoint_id: str,
        request_id: str,
        *,
        status_url: str | None = None,
    ) -> dict[str, Any]:
        url = status_url or self._fallback_status_url(endpoint_id, request_id)
        _status, parsed, _hdrs = self._request("GET", url, retry_5xx=True, retry_url_errors=True)
        if not isinstance(parsed, dict):
            raise FalQueueError(f"unexpected status response for {request_id!r}")
        return parsed

    def result(
        self,
        endpoint_id: str,
        request_id: str,
        *,
        response_url: str | None = None,
    ) -> dict[str, Any]:
        url = response_url or self._fallback_response_url(endpoint_id, request_id)
        _status, parsed, _hdrs = self._request("GET", url, retry_5xx=True, retry_url_errors=True)
        if not isinstance(parsed, dict):
            raise FalQueueError(f"unexpected result response for {request_id!r}")
        return parsed