"""Backward-compatible manifest loading (Buzzy / Seedance historical records)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .constants import (
    FAL_I2V_DEFAULT_DURATION_SEC,
    LEGACY_I2V_MODEL_BUZZY,
    LEGACY_I2V_MODEL_SEEDANCE,
    LEGACY_IMAGE_MODEL_BUZZY,
    LEGACY_IMAGE_MODEL_SEEDANCE,
    MediaProvider,
    canonical_media_provider,
    default_media_provider,
    is_deprecated_provider,
)


def default_image_model_for_provider(provider: str | MediaProvider) -> str:
    canonical = canonical_media_provider(provider)
    if canonical == MediaProvider.BUZZY.value:
        return LEGACY_IMAGE_MODEL_BUZZY
    if canonical == MediaProvider.SEEDANCE.value:
        return LEGACY_IMAGE_MODEL_SEEDANCE
    from .constants import FAL_IMAGE_MODEL_EDIT

    return FAL_IMAGE_MODEL_EDIT


def default_video_model_for_provider(provider: str | MediaProvider) -> str:
    canonical = canonical_media_provider(provider)
    if canonical == MediaProvider.BUZZY.value:
        return LEGACY_I2V_MODEL_BUZZY
    if canonical == MediaProvider.SEEDANCE.value:
        return LEGACY_I2V_MODEL_SEEDANCE
    from .constants import FAL_I2V_MODEL

    return FAL_I2V_MODEL


def _infer_legacy_provider(raw: Mapping[str, Any]) -> str | None:
    provider = raw.get("provider")
    if provider is not None and is_deprecated_provider(str(provider)):
        return str(provider)
    video_model = str(raw.get("video_model") or raw.get("buzzy_model") or "")
    lower = video_model.lower()
    if "buzzy" in lower:
        return MediaProvider.BUZZY.value
    if "seedance" in lower:
        return MediaProvider.SEEDANCE.value
    for cut in raw.get("cuts") or []:
        if not isinstance(cut, Mapping):
            continue
        if cut.get("buzzy_i2v_prompt") and not cut.get("i2v_prompt"):
            return MediaProvider.BUZZY.value
    return None


def coerce_cut_spec(raw: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(raw)
    if not out.get("i2v_prompt") and out.get("buzzy_i2v_prompt"):
        out["i2v_prompt"] = out["buzzy_i2v_prompt"]
    out.pop("buzzy_i2v_prompt", None)
    return out


def coerce_production_manifest(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize historical manifests for ``ProductionManifest.model_validate``."""
    out = dict(raw)
    if not out.get("provider"):
        legacy = _infer_legacy_provider(raw)
        out["provider"] = legacy or default_media_provider().value

    provider = canonical_media_provider(str(out["provider"]))
    out["provider"] = provider
    out.pop("buzzy_model", None)

    cuts = [coerce_cut_spec(c) for c in out.get("cuts") or [] if isinstance(c, Mapping)]
    out["cuts"] = cuts

    if not out.get("image_model"):
        out["image_model"] = default_image_model_for_provider(provider)
    if not out.get("video_model"):
        out["video_model"] = default_video_model_for_provider(provider)

    if out.get("default_i2v_duration_sec") is None:
        out["default_i2v_duration_sec"] = FAL_I2V_DEFAULT_DURATION_SEC

    return out


def reject_deprecated_provider_for_new_run(
    provider: str | MediaProvider,
    *,
    allow_legacy_media_provider: bool = False,
) -> str | None:
    """Return an error message when a new run selects a deprecated provider."""
    if allow_legacy_media_provider:
        return None
    if is_deprecated_provider(provider):
        name = provider.value if isinstance(provider, MediaProvider) else str(provider)
        return (
            f"deprecated media provider {name!r} for new production runs; "
            "use fal.ai (default) or pass allow_legacy_media_provider=true for explicit legacy replay"
        )
    return None