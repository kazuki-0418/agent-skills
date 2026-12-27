"""USD cost estimates for fal.ai production defaults."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .constants import (
    FAL_I2V_DEFAULT_DURATION_SEC,
    FAL_I2V_MODEL,
    FAL_SFX_MODEL,
    FAL_V2A_MODEL,
    RATE_ELEVENLABS_SFX_V3_PER_SEC_USD,
    RATE_KLING_V4_FLASH_720P_PER_SEC_USD,
    RATE_MIRELO_V2A_PER_SEC_USD,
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


def estimate_sfx_cue_cost_usd(duration_sec: float, *, endpoint_id: str = FAL_SFX_MODEL) -> float:
    if duration_sec < 0:
        raise ValueError("duration_sec must be non-negative")
    if endpoint_id == FAL_SFX_MODEL:
        return duration_sec * RATE_ELEVENLABS_SFX_V3_PER_SEC_USD
    return duration_sec * RATE_ELEVENLABS_SFX_V3_PER_SEC_USD


def estimate_v2a_cost_usd(duration_sec: float) -> float:
    if duration_sec < 0:
        raise ValueError("duration_sec must be non-negative")
    return duration_sec * RATE_MIRELO_V2A_PER_SEC_USD


def estimate_edit_spec_audio_usd(edit_spec: Any | None, *, default_clip_sec: float) -> float:
    """USD for uncached SFX cues + opt-in Mirelo V2A cuts in an edit_spec."""
    if edit_spec is None:
        return 0.0
    if hasattr(edit_spec, "model_dump"):
        data = edit_spec.model_dump(mode="json")
    elif isinstance(edit_spec, dict):
        data = edit_spec
    else:
        return 0.0
    total = 0.0
    for cue in data.get("audio_cues") or []:
        if not isinstance(cue, dict):
            continue
        dur = float(cue.get("duration_sec") or 0)
        hint = cue.get("model_hint") or "elevenlabs_sfx_v3"
        if hint == "mirelo_sfx_v2":
            total += estimate_v2a_cost_usd(dur)
        else:
            total += estimate_sfx_cue_cost_usd(dur)
    for cut in data.get("cuts") or []:
        if isinstance(cut, dict) and cut.get("require_video_sync_sfx"):
            total += estimate_v2a_cost_usd(float(default_clip_sec))
    return total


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