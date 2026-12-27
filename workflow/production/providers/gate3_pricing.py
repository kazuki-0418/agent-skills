"""Gate 3 USD pre-flight for uncached I2V (live fal Pricing Estimate API or local rates)."""

from __future__ import annotations

import os
from typing import Any, Callable, TYPE_CHECKING

from .cost import (
    build_i2v_pricing_estimate_items,
    estimate_uncached_i2v_usd,
)
from .fal_adapter import FalPricingEstimateResult, FalQueueAdapter, estimate_cost_local

if TYPE_CHECKING:
    from ..manifest import ProductionManifest

Gate3CostEstimator = Callable[["ProductionManifest", int], FalPricingEstimateResult | float]


def gate3_i2v_estimate_usd(
    manifest: ProductionManifest,
    uncached_cut_count: int,
    *,
    cost_estimator: Gate3CostEstimator | None = None,
    fal_adapter: FalQueueAdapter | None = None,
    require_live_pricing: bool = False,
) -> tuple[float, str]:
    """Return ``(total_usd, estimate_source)`` for Gate 3 budget guard."""
    if uncached_cut_count <= 0:
        return 0.0, "none"

    if cost_estimator is not None:
        estimate = cost_estimator(manifest, uncached_cut_count)
        if isinstance(estimate, FalPricingEstimateResult):
            return estimate.total_cost_usd, estimate.pricing_mode or "injected"
        return float(estimate), "injected"

    has_live_key = bool(os.environ.get("FAL_KEY")) or (
        fal_adapter is not None and bool(fal_adapter.api_key)
    )
    if has_live_key or require_live_pricing:
        if not has_live_key:
            from .fal_adapter import FalUnpriceableError

            raise FalUnpriceableError(
                "gate3_require_live_pricing but FAL_KEY is not configured"
            )
        adapter = fal_adapter or FalQueueAdapter()
        items = build_i2v_pricing_estimate_items(
            endpoint_id=manifest.video_model,
            duration_sec=float(manifest.default_i2v_duration_sec),
            count=uncached_cut_count,
        )
        result = adapter.estimate_cost(items, account_pricing=True)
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