"""USD cost estimates for fal.ai production defaults."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .constants import (
    FAL_I2V_DEFAULT_DURATION_SEC,
    FAL_I2V_MODEL,
    RATE_KLING_V4_FLASH_720P_PER_SEC_USD,
    RATE_NANO_BANANA_1K_IMAGE_USD,
)


def estimate_keyframe_image_cost_usd(*, image_count: int = 1) -> float:
    if image_count < 0:
        raise ValueError("image_count must be non-negative")
    return image_count * RATE_NANO_BANANA_1K_IMAGE_USD


def estimate_i2v_clip_cost_usd(duration_sec: float = FAL_I2V_DEFAULT_DURATION_SEC) -> float:
    if duration_sec < 0:
        raise ValueError("duration_sec must be non-negative")
    return duration_sec * RATE_KLING_V4_FLASH_720P_PER_SEC_USD


def estimate_manifest_usd(
    manifest: Mapping[str, Any] | Any,
    *,
    duration_sec_per_cut: float = FAL_I2V_DEFAULT_DURATION_SEC,
) -> dict[str, float]:
    """Return line-item USD estimates for keyframes + I2V clips."""
    if hasattr(manifest, "model_dump"):
        manifest = manifest.model_dump(mode="json")
    cuts = manifest.get("cuts") or []
    raw_duration = manifest.get("default_i2v_duration_sec", duration_sec_per_cut)
    try:
        per_cut_duration = float(raw_duration)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        per_cut_duration = duration_sec_per_cut

    cut_count = len(cuts)
    keyframe_usd = estimate_keyframe_image_cost_usd(image_count=cut_count)
    i2v_usd = cut_count * estimate_i2v_clip_cost_usd(per_cut_duration)
    return {
        "keyframes_usd": keyframe_usd,
        "i2v_clips_usd": i2v_usd,
        "total_usd": keyframe_usd + i2v_usd,
        "duration_sec_per_cut": per_cut_duration,
        "cut_count": float(cut_count),
    }


def cut_count_from_manifest(manifest: Mapping[str, Any]) -> int:
    cuts: Sequence[object] = manifest.get("cuts") or []  # type: ignore[assignment]
    return len(cuts)


def build_i2v_pricing_estimate_items(
    *,
    endpoint_id: str,
    duration_sec: float,
    count: int,
) -> list[dict[str, Any]]:
    if count < 0:
        raise ValueError("count must be non-negative")
    dur = int(duration_sec) if float(duration_sec).is_integer() else duration_sec
    fragment = {"duration": dur}
    return [
        {"endpoint_id": endpoint_id, "input": dict(fragment)}
        for _ in range(count)
    ]


def estimate_uncached_i2v_usd(
    *,
    uncached_cut_count: int,
    duration_sec_per_cut: float = FAL_I2V_DEFAULT_DURATION_SEC,
    endpoint_id: str = FAL_I2V_MODEL,
) -> float:
    """Local verified-rate estimate for Gate 3 pre-flight (no HTTP)."""
    if uncached_cut_count < 0:
        raise ValueError("uncached_cut_count must be non-negative")
    per = estimate_i2v_clip_cost_usd(duration_sec_per_cut)
    return uncached_cut_count * per