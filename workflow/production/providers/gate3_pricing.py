"""Gate 3 USD pre-flight for uncached I2V (live fal Pricing Estimate API or local rates)."""

from __future__ import annotations

import os
from typing import Any, Callable, TYPE_CHECKING

from .cost import (
    build_i2v_pricing_estimate_items,
    estimate_edit_spec_audio_usd,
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


def _gate3_audio_items(manifest: ProductionManifest) -> list[dict[str, Any]]:
    edit_spec = manifest.edit_spec
    if edit_spec is None:
        return []
    items: list[dict[str, Any]] = []
    from .constants import FAL_SFX_MODEL, FAL_V2A_MODEL

    for cue in edit_spec.audio_cues:
        endpoint = FAL_SFX_MODEL
        if cue.model_hint == "mirelo_sfx_v2":
            endpoint = FAL_V2A_MODEL
        items.append(
            {
                "endpoint_id": endpoint,
                "input": {
                    "duration_seconds": cue.duration_sec,
                    "duration": cue.duration_sec,
                },
            }
        )
    clip_sec = float(manifest.default_i2v_duration_sec)
    for cut in edit_spec.cuts:
        if cut.require_video_sync_sfx:
            items.append(
                {
                    "endpoint_id": FAL_V2A_MODEL,
                    "input": {"duration": clip_sec},
                }
            )
    return items


def gate3_i2v_estimate_usd(
    manifest: ProductionManifest,
    uncached_cut_count: int,
    *,
    cost_estimator: Gate3CostEstimator | None = None,
    fal_adapter: FalQueueAdapter | None = None,
    use_live_pricing: bool = False,
    require_live_pricing: bool = False,
    include_audio_preflight: bool = True,
) -> tuple[float, str]:
    """Return ``(total_usd, estimate_source)`` for Gate 3 budget guard.

  Live pricing runs only when explicitly requested via ``fal_adapter``,
    ``use_live_pricing``, or ``require_live_pricing`` — not from ambient ``FAL_KEY`` alone.
    """
    audio_usd = 0.0
    if include_audio_preflight:
        audio_usd = estimate_edit_spec_audio_usd(
            manifest.edit_spec,
            default_clip_sec=float(manifest.default_i2v_duration_sec),
        )

    if uncached_cut_count <= 0 and audio_usd <= 0:
        return 0.0, "none"

    if cost_estimator is not None:
        estimate = cost_estimator(manifest, uncached_cut_count)
        if isinstance(estimate, FalPricingEstimateResult):
            return estimate.total_cost_usd + audio_usd, estimate.pricing_mode or "injected"
        return float(estimate) + audio_usd, "injected"

    wants_live = bool(fal_adapter is not None or use_live_pricing or require_live_pricing)
    if wants_live:
        audio_usd = 0.0
        adapter = fal_adapter or FalQueueAdapter()
        if not (adapter.api_key or os.environ.get("FAL_KEY")):
            raise FalUnpriceableError(
                "gate3 live pricing requested but FAL_KEY is not configured"
            )
        i2v_total = 0.0
        if uncached_cut_count > 0:
            result = _estimate_live_usd_batched(
                adapter,
                endpoint_id=manifest.video_model,
                duration_sec=float(manifest.default_i2v_duration_sec),
                uncached_cut_count=uncached_cut_count,
            )
            i2v_total = result.total_cost_usd
        live_audio_usd = 0.0
        audio_items = _gate3_audio_items(manifest)
        if audio_items:
            for offset in range(0, len(audio_items), FAL_PRICING_MAX_ITEMS_PER_REQUEST):
                chunk = audio_items[offset : offset + FAL_PRICING_MAX_ITEMS_PER_REQUEST]
                try:
                    audio_result = adapter.estimate_cost(chunk, account_pricing=True)
                except FalUnpriceableError:
                    raise
                except FalQueueError as exc:
                    raise FalUnpriceableError(f"fal live audio pricing unavailable: {exc}") from exc
                except FalValidationError as exc:
                    raise FalUnpriceableError(f"fal live audio pricing invalid: {exc}") from exc
                live_audio_usd += audio_result.total_cost_usd
        return i2v_total + live_audio_usd, "live_api"

    i2v_total = estimate_uncached_i2v_usd(
        uncached_cut_count=uncached_cut_count,
        duration_sec_per_cut=float(manifest.default_i2v_duration_sec),
        endpoint_id=manifest.video_model,
    )
    return i2v_total + audio_usd, "local_rates"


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