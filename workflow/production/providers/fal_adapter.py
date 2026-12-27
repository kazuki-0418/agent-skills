"""fal.ai Queue API helper (HTTP/SDK-ready; uses ``FAL_KEY``; never embed secrets)."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Callable, Protocol
from urllib.parse import urlencode, urljoin

from .constants import (
    FAL_I2V_MAX_DURATION_SEC,
    FAL_I2V_MIN_DURATION_SEC,
    FAL_QUEUE_BASE,
    FAL_SFX_MAX_DURATION_SEC,
    FAL_SFX_MODEL,
    FAL_V2A_MODEL,
    FAL_V2A_NUM_SAMPLES,
    FAL_V2A_PRESERVE_SPEECH,
)
from .cost import estimate_i2v_clip_cost_usd, estimate_sfx_cue_cost_usd, estimate_v2a_cost_usd


class FalValidationError(ValueError):
    """422 or other client-side validation failure from fal.ai (no retry)."""


class FalQueueError(RuntimeError):
    """Transient or terminal queue failure."""


class FalUnpriceableError(FalValidationError):
    """Pricing estimate cannot price one or more requested endpoints (fail-closed)."""


FAL_PRICING_ESTIMATE_BASE = "https://api.fal.ai/v1/models/pricing/estimate"
FAL_I2V_BATCH_MAX_ITEMS = 16
FAL_PRICING_MAX_ITEMS_PER_REQUEST = 20

_INCOMPLETE_PRICING_STATUSES = frozenset(
    {
        "partial",
        "not_supported",
        "error",
        "failed",
        "failure",
        "unsupported",
        "unavailable",
        "warned",
    }
)


@dataclass(frozen=True)
class FalSubmitResponse:
    """Parsed queue submit body plus polling URLs when returned by fal.ai."""

    request_id: str | None
    status_url: str | None
    response_url: str | None
    raw: dict[str, Any]


@dataclass(frozen=True)
class FalI2VBatchRequest:
    endpoint_id: str
    prompt: str
    start_image_url: str | None = None
    image_url: str | None = None
    duration_sec: int | float = 4
    resolution: str = "720p"
    extra: dict[str, Any] | None = None


@dataclass(frozen=True)
class FalI2VBatchItemResult:
    index: int
    ok: bool
    response: FalSubmitResponse | None = None
    error: str | None = None
    validation_failed: bool = False


@dataclass(frozen=True)
class FalPricingEstimateLine:
    endpoint_id: str
    cost_usd: float
    raw: dict[str, Any]


@dataclass(frozen=True)
class FalPricingEstimateResult:
    total_cost_usd: float
    items: tuple[FalPricingEstimateLine, ...]
    pricing_mode: str
    raw: dict[str, Any]


class FalPricingEstimator(Protocol):
    def estimate_cost(
        self, items: list[dict[str, Any]], *, account_pricing: bool = True
    ) -> FalPricingEstimateResult: ...


def validate_webhook_url(webhook_url: str | None) -> str | None:
    if webhook_url is None:
        return None
    url = webhook_url.strip()
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise FalValidationError("webhook_url must use https:// scheme")
    return url


def queue_app_path(endpoint_id: str) -> str:
    """First two path segments (``owner/app``) for queue status/result fallbacks."""
    parts = [p for p in endpoint_id.strip().strip("/").split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return "/".join(parts)


def estimate_cost_local(items: list[dict[str, Any]]) -> FalPricingEstimateResult:
    """Offline USD estimate from verified list rates (unit tests / no HTTP injector)."""
    lines: list[FalPricingEstimateLine] = []
    total = 0.0
    for item in items:
        endpoint_id = str(item.get("endpoint_id") or item.get("model") or "")
        inp = item.get("input") if isinstance(item.get("input"), dict) else item
        duration = inp.get("duration") if isinstance(inp, dict) else None
        if duration is None:
            duration = (
                inp.get("duration_seconds")
                if isinstance(inp, dict)
                else None
            )
        if duration is None:
            duration = item.get("duration_sec", 4)
        endpoint_norm = endpoint_id.strip().lower()
        if endpoint_norm == FAL_SFX_MODEL or "sound-effects" in endpoint_norm:
            cost = estimate_sfx_cue_cost_usd(float(duration), endpoint_id=endpoint_id)
        elif endpoint_norm == FAL_V2A_MODEL or "video-to-audio" in endpoint_norm:
            cost = estimate_v2a_cost_usd(float(duration))
        else:
            cost = estimate_i2v_clip_cost_usd(float(duration))
        raw_line = {"endpoint_id": endpoint_id, "cost_usd": cost, "source": "local_rates"}
        lines.append(FalPricingEstimateLine(endpoint_id=endpoint_id, cost_usd=cost, raw=raw_line))
        total += cost
    return FalPricingEstimateResult(
        total_cost_usd=total,
        items=tuple(lines),
        pricing_mode="local_rates",
        raw={"items": [ln.raw for ln in lines], "total_cost_usd": total},
    )


@dataclass
class FalQueueAdapter:
    """Minimal Queue API client for MCP-backed or scripted production runs."""

    api_key: str | None = None
    base_url: str = FAL_QUEUE_BASE
    pricing_base_url: str = FAL_PRICING_ESTIMATE_BASE
    max_5xx_retries: int = 3
    retry_backoff_sec: float = 1.0
    pricing_estimator: Callable[[list[dict[str, Any]], bool], FalPricingEstimateResult] | None = None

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
        body: dict[str, Any] | list[Any] | None = None,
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

    def _submit_url(self, endpoint_id: str, *, webhook_url: str | None = None) -> str:
        endpoint = endpoint_id.strip().lstrip("/")
        url = f"{self.base_url.rstrip('/')}/{endpoint}"
        hook = validate_webhook_url(webhook_url)
        if hook:
            url = f"{url}?{urlencode({'fal_webhook': hook})}"
        return url

    def submit(
        self,
        endpoint_id: str,
        input_payload: dict[str, Any],
        *,
        webhook_url: str | None = None,
    ) -> FalSubmitResponse:
        """POST ``https://queue.fal.run/{endpoint_id}`` (full model path).

        Does not retry POST on 5xx/timeout after send (avoids duplicate queue jobs).
        """
        url = self._submit_url(endpoint_id, webhook_url=webhook_url)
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

    @staticmethod
    def validate_sfx_input(
        *,
        prompt: str,
        duration_sec: float,
        loop: bool = False,
    ) -> dict[str, Any]:
        if not (prompt or "").strip():
            raise FalValidationError("prompt must be non-empty for SFX")
        duration = float(duration_sec)
        if duration <= 0 or duration > FAL_SFX_MAX_DURATION_SEC:
            raise FalValidationError(
                f"duration_sec must be in (0, {FAL_SFX_MAX_DURATION_SEC}] for ElevenLabs SFX v3"
            )
        return {"text": prompt.strip(), "duration_seconds": duration, "loop": bool(loop)}

    def submit_sfx(
        self,
        *,
        prompt: str,
        duration_sec: float,
        loop: bool = False,
        endpoint_id: str = FAL_SFX_MODEL,
        webhook_url: str | None = None,
    ) -> FalSubmitResponse:
        payload = self.validate_sfx_input(prompt=prompt, duration_sec=duration_sec, loop=loop)
        return self.submit(endpoint_id, payload, webhook_url=webhook_url)

    @staticmethod
    def validate_video_to_audio_input(
        *,
        video_url: str,
        duration_sec: float | None = None,
    ) -> dict[str, Any]:
        url = (video_url or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise FalValidationError("video_url must be an https URL for Mirelo video-to-audio")
        payload: dict[str, Any] = {
            "video_url": url,
            "num_samples": FAL_V2A_NUM_SAMPLES,
            "preserve_speech": FAL_V2A_PRESERVE_SPEECH,
        }
        if duration_sec is not None:
            duration = float(duration_sec)
            if duration <= 0:
                raise FalValidationError("duration_sec must be positive when provided for V2A")
            payload["duration"] = duration
        return payload

    def submit_video_to_audio(
        self,
        *,
        video_url: str,
        duration_sec: float | None = None,
        endpoint_id: str = FAL_V2A_MODEL,
        webhook_url: str | None = None,
    ) -> FalSubmitResponse:
        payload = self.validate_video_to_audio_input(video_url=video_url, duration_sec=duration_sec)
        return self.submit(endpoint_id, payload, webhook_url=webhook_url)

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
        webhook_url: str | None = None,
    ) -> FalSubmitResponse:
        fragment = self.validate_i2v_input(
            prompt=prompt,
            start_image_url=start_image_url,
            image_url=image_url,
            duration_sec=duration_sec,
            resolution=resolution,
        )
        merged_extra: dict[str, Any] = dict(extra or {})
        merged_extra.pop("image_url", None)
        # Validated fields must win over caller ``extra`` (422 guards cannot be bypassed).
        payload = {**merged_extra, **fragment}
        return self.submit(endpoint_id, payload, webhook_url=webhook_url)

    def submit_i2v_batch(
        self,
        requests: list[FalI2VBatchRequest],
        *,
        max_batch_size: int = FAL_I2V_BATCH_MAX_ITEMS,
        max_workers: int = 8,
        webhook_url: str | None = None,
    ) -> list[FalI2VBatchItemResult]:
        """Validate all items, then submit concurrently (no blind POST retries)."""
        if max_batch_size > FAL_I2V_BATCH_MAX_ITEMS:
            raise ValueError(
                f"max_batch_size={max_batch_size} exceeds fal.ai hard cap {FAL_I2V_BATCH_MAX_ITEMS}"
            )
        if max_batch_size < 1:
            raise ValueError("max_batch_size must be at least 1")
        if len(requests) > max_batch_size:
            raise FalValidationError(
                f"batch size {len(requests)} exceeds max_batch_size={max_batch_size}"
            )
        validated: list[tuple[int, str, dict[str, Any]]] = []
        validation_errors: list[FalI2VBatchItemResult] = []
        hook = validate_webhook_url(webhook_url)
        for index, req in enumerate(requests):
            try:
                fragment = self.validate_i2v_input(
                    prompt=req.prompt,
                    start_image_url=req.start_image_url,
                    image_url=req.image_url,
                    duration_sec=req.duration_sec,
                    resolution=req.resolution,
                )
                merged_extra: dict[str, Any] = dict(req.extra or {})
                merged_extra.pop("image_url", None)
                payload = {**merged_extra, **fragment}
                validated.append((index, req.endpoint_id, payload))
            except FalValidationError as exc:
                validation_errors.append(
                    FalI2VBatchItemResult(
                        index=index,
                        ok=False,
                        error=str(exc),
                        validation_failed=True,
                    )
                )
        if validation_errors:
            raise FalValidationError(
                "batch validation failed before submit: "
                + "; ".join(f"#{r.index}: {r.error}" for r in validation_errors)
            )

        results: list[FalI2VBatchItemResult | None] = [None] * len(requests)

        def _one(item: tuple[int, str, dict[str, Any]]) -> FalI2VBatchItemResult:
            index, endpoint_id, payload = item
            try:
                resp = self.submit(endpoint_id, payload, webhook_url=hook)
                return FalI2VBatchItemResult(index=index, ok=True, response=resp)
            except FalValidationError as exc:
                return FalI2VBatchItemResult(
                    index=index,
                    ok=False,
                    error=str(exc),
                    validation_failed=True,
                )
            except FalQueueError as exc:
                return FalI2VBatchItemResult(index=index, ok=False, error=str(exc))

        workers = min(max_workers, max(1, len(validated)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_one, item): item[0] for item in validated}
            for future in as_completed(futures):
                result = future.result()
                results[result.index] = result

        return [r if r is not None else FalI2VBatchItemResult(index=i, ok=False, error="missing result") for i, r in enumerate(results)]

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

    @staticmethod
    def _coerce_cost_usd(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _validate_pricing_completeness(
        parsed: dict[str, Any],
        *,
        lines: list[FalPricingEstimateLine],
        total: float,
        expected_item_count: int,
    ) -> None:
        top_status = str(parsed.get("status") or "").strip().lower()
        if not top_status:
            for line in lines:
                line_status = str(line.raw.get("status") or "").strip().lower()
                if line_status in _INCOMPLETE_PRICING_STATUSES:
                    raise FalUnpriceableError(
                        f"incomplete fal pricing line for {line.endpoint_id!r} "
                        f"(status={line_status!r}, top-level status missing)"
                    )
        if top_status in _INCOMPLETE_PRICING_STATUSES:
            raise FalUnpriceableError(f"incomplete fal pricing estimate (status={top_status!r})")
        top_error = parsed.get("error")
        if top_error:
            raise FalUnpriceableError(f"fal pricing estimate error: {top_error!r}")
        warnings = parsed.get("warnings") or []
        if warnings:
            raise FalUnpriceableError(f"fal pricing estimate warnings: {warnings!r}")

        for line in lines:
            raw = line.raw
            status = str(raw.get("status") or "").strip().lower()
            if status in _INCOMPLETE_PRICING_STATUSES:
                raise FalUnpriceableError(
                    f"incomplete fal pricing line for {line.endpoint_id!r} (status={status!r})"
                )
            item_error = raw.get("error")
            if item_error:
                raise FalUnpriceableError(f"fal pricing line error: {item_error!r}")

        if expected_item_count > 0 and len(lines) < expected_item_count:
            raise FalUnpriceableError(
                f"fal pricing estimate returned {len(lines)} line(s), expected {expected_item_count}"
            )
        if expected_item_count > 0 and total <= 0.0:
            raise FalUnpriceableError("fal pricing estimate total is zero for a non-empty request")

    @staticmethod
    def _parse_pricing_response(
        parsed: dict[str, Any],
        *,
        expected_item_count: int = 0,
    ) -> FalPricingEstimateResult:
        total_raw = (
            parsed.get("total_cost_usd"),
            parsed.get("total_cost"),
            parsed.get("estimated_total_usd"),
            parsed.get("cost_total"),
            parsed.get("cost_subtotal"),
        )
        total: float | None = None
        for candidate in total_raw:
            total = FalQueueAdapter._coerce_cost_usd(candidate)
            if total is not None:
                break
        if total is None:
            total = 0.0

        pricing_mode = str(
            parsed.get("pricing_mode")
            or parsed.get("mode")
            or ("account_pricing" if parsed.get("account_pricing") else "api")
        )
        raw_items = (
            parsed.get("items")
            or parsed.get("estimates")
            or parsed.get("breakdown")
            or parsed.get("per_request")
            or []
        )
        lines: list[FalPricingEstimateLine] = []
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                endpoint_id = str(
                    entry.get("endpoint_id") or entry.get("model") or entry.get("endpoint") or ""
                )
                cost_raw = (
                    entry.get("cost_usd"),
                    entry.get("cost"),
                    entry.get("estimated_cost_usd"),
                    entry.get("cost_total"),
                    entry.get("cost_subtotal"),
                    entry.get("amount"),
                )
                cost = 0.0
                for candidate in cost_raw:
                    parsed_cost = FalQueueAdapter._coerce_cost_usd(candidate)
                    if parsed_cost is not None:
                        cost = parsed_cost
                        break
                lines.append(
                    FalPricingEstimateLine(endpoint_id=endpoint_id, cost_usd=cost, raw=dict(entry))
                )
        if not lines and total > 0:
            lines.append(FalPricingEstimateLine(endpoint_id="", cost_usd=total, raw=dict(parsed)))
        elif lines and total == 0.0:
            summed = sum(line.cost_usd for line in lines)
            if summed > 0:
                total = summed
        FalQueueAdapter._validate_pricing_completeness(
            parsed,
            lines=lines,
            total=total,
            expected_item_count=expected_item_count,
        )
        return FalPricingEstimateResult(
            total_cost_usd=total,
            items=tuple(lines),
            pricing_mode=pricing_mode,
            raw=parsed,
        )

    def estimate_cost(
        self,
        items: list[dict[str, Any]],
        *,
        account_pricing: bool = True,
    ) -> FalPricingEstimateResult:
        """POST pricing estimate (live API), injector, or local verified rates without ``FAL_KEY``."""
        if self.pricing_estimator is not None:
            return self.pricing_estimator(items, account_pricing)
        if not (self.api_key or os.environ.get("FAL_KEY")):
            return estimate_cost_local(items)
        if not items:
            return FalPricingEstimateResult(
                total_cost_usd=0.0,
                items=(),
                pricing_mode="empty",
                raw={},
            )
        url = self.pricing_base_url
        if account_pricing:
            url = f"{url}?{urlencode({'expand': 'account_pricing'})}"
        body = {"items": items}
        _status, parsed, _hdrs = self._request(
            "POST",
            url,
            body=body,
            retry_5xx=True,
            retry_url_errors=True,
        )
        if not isinstance(parsed, dict):
            raise FalQueueError("unexpected pricing estimate response")
        return self._parse_pricing_response(parsed, expected_item_count=len(items))