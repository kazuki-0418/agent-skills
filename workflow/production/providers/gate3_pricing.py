"""Gate 3 USD pre-flight for uncached I2V (live fal Pricing Estimate API or local rates)."""

from __future__ import annotations

import os
from typing import Callable, TYPE_CHECKING

from .cost import (
    build_i2v_pricing_estimate_items,
    estimate_uncached_i2v_usd,
)
from .fal_adapter import (
    FAL_PRICING_MAX_ITEMS_PER_REQUEST,
    FalPricingEstimateResult,
    FalQueueAdapter,
    FalQueueError,
    FalUnpriceableError,
    FalValidationError,
    estimate_cost_local,
)

if TYPE_CHECKING:
    from ..manifest import ProductionManifest

Gate3CostEstimator = Callable[["ProductionManifest", int], FalPricingEstimateResult | float]


def _estimate_live_usd_batched(
    adapter: FalQueueAdapter,
    *,
    endpoint_id: str,
    duration_sec: float,
    uncached_cut_count: int,
) -> FalPricingEstimateResult:
    items = build_i2v_pricing_estimate_items(
        endpoint_id=endpoint_id,
        duration_sec=duration_sec,
        count=uncached_cut_count,
    )
    if not items:
        return FalPricingEstimateResult(
            total_cost_usd=0.0,
            items=(),
            pricing_mode="live_api",
            raw={},
        )
    total = 0.0
    merged_lines: list = []
    merged_raw: list[dict] = []
    for offset in range(0, len(items), FAL_PRICING_MAX_ITEMS_PER_REQUEST):
        chunk = items[offset : offset + FAL_PRICING_MAX_ITEMS_PER_REQUEST]
        try:
            result = adapter.estimate_cost(chunk, account_pricing=True)
        except FalUnpriceableError:
            raise
        except FalQueueError as exc:
            raise FalUnpriceableError(f"fal live pricing unavailable: {exc}") from exc
        except FalValidationError as exc:
            raise FalUnpriceableError(f"fal live pricing invalid: {exc}") from exc
        total += result.total_cost_usd
        merged_lines.extend(result.items)
        merged_raw.append(result.raw)
    return FalPricingEstimateResult(
        total_cost_usd=total,
        items=tuple(merged_lines),
        pricing_mode="live_api",
        raw={"chunks": merged_raw, "total_cost_usd": total},
    )


def gate3_i2v_estimate_usd(
    manifest: ProductionManifest,
    uncached_cut_count: int,
    *,
    cost_estimator: Gate3CostEstimator | None = None,
    fal_adapter: FalQueueAdapter | None = None,
    use_live_pricing: bool = False,
    require_live_pricing: bool = False,
) -> tuple[float, str]:
    """Return ``(total_usd, estimate_source)`` for Gate 3 budget guard.

  Live pricing runs only when explicitly requested via ``fal_adapter``,
    ``use_live_pricing``, or ``require_live_pricing`` — not from ambient ``FAL_KEY`` alone.
    """
    if uncached_cut_count <= 0:
        return 0.0, "none"

    if cost_estimator is not None:
        estimate = cost_estimator(manifest, uncached_cut_count)
        if isinstance(estimate, FalPricingEstimateResult):
            return estimate.total_cost_usd, estimate.pricing_mode or "injected"
        return float(estimate), "injected"

    wants_live = bool(fal_adapter is not None or use_live_pricing or require_live_pricing)
    if wants_live:
        adapter = fal_adapter or FalQueueAdapter()
        if not (adapter.api_key or os.environ.get("FAL_KEY")):
            raise FalUnpriceableError(
                "gate3 live pricing requested but FAL_KEY is not configured"
            )
        result = _estimate_live_usd_batched(
            adapter,
            endpoint_id=manifest.video_model,
            duration_sec=float(manifest.default_i2v_duration_sec),
            uncached_cut_count=uncached_cut_count,
        )
        return result.total_cost_usd, "live_api"

    total = estimate_uncached_i2v_usd(
        uncached_cut_count=uncached_cut_count,
        duration_sec_per_cut=float(manifest.default_i2v_duration_sec),
        endpoint_id=manifest.video_model,
    )
    return total, "local_rates"


def gate3_local_fallback_estimate(
    manifest: ProductionManifest,
    uncached_cut_count: int,
) -> FalPricingEstimateResult:
    items = build_i2v_pricing_estimate_items(
        endpoint_id=manifest.video_model,
        duration_sec=float(manifest.default_i2v_duration_sec),
        count=uncached_cut_count,
    )
    return estimate_cost_local(items)