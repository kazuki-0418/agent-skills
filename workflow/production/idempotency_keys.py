"""Paid I2V idempotency key helpers (fal + legacy Buzzy)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .idempotency import IdempotencyCache
from .providers.constants import FAL_I2V_MODEL, LEGACY_I2V_MODEL_BUZZY

if TYPE_CHECKING:
    from .manifest import CutI2VSpec, ProductionManifest


def fal_i2v_paid_key(
    cache: IdempotencyCache,
    *,
    manifest: ProductionManifest,
    cut: CutI2VSpec,
    reference_hash: str,
) -> str:
    return cache.paid_key(
        operation="fal_i2v",
        model=manifest.video_model or FAL_I2V_MODEL,
        prompt=cut.i2v_prompt,
        reference_hash=reference_hash,
        params={
            "timing_sec": cut.timing_sec,
            "cut_index": cut.cut_index,
            "provider": manifest.provider,
        },
    )


def legacy_buzzy_i2v_paid_key(
    cache: IdempotencyCache,
    *,
    cut: CutI2VSpec,
    reference_hash: str,
) -> str:
    """Pre-migration idempotency key shape (no ``provider`` in params)."""
    return cache.paid_key(
        operation="buzzy_i2v",
        model=LEGACY_I2V_MODEL_BUZZY,
        prompt=cut.i2v_prompt,
        reference_hash=reference_hash,
        params={
            "timing_sec": cut.timing_sec,
            "cut_index": cut.cut_index,
        },
    )


def i2v_cache_lookup_keys(
    cache: IdempotencyCache,
    *,
    manifest: ProductionManifest,
    cut: CutI2VSpec,
    reference_hash: str,
) -> tuple[str, ...]:
    """Primary fal key first, then legacy Buzzy key for resume without double-billing."""
    primary = fal_i2v_paid_key(cache, manifest=manifest, cut=cut, reference_hash=reference_hash)
    legacy = legacy_buzzy_i2v_paid_key(cache, cut=cut, reference_hash=reference_hash)
    if legacy == primary:
        return (primary,)
    return (primary, legacy)


def resolve_i2v_cached_artifact(
    cache: IdempotencyCache,
    *,
    manifest: ProductionManifest,
    cut: CutI2VSpec,
    reference_hash: str,
) -> tuple[str, str | None]:
    """Return (write_key, cached_relative_path_or_none)."""
    keys = i2v_cache_lookup_keys(
        cache, manifest=manifest, cut=cut, reference_hash=reference_hash
    )
    write_key = keys[0]
    for key in keys:
        hit = cache.get(key)
        if hit is not None:
            return write_key, str(hit)
    return write_key, None