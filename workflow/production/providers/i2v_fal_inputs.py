"""Resolve fal I2V start-frame inputs from manifest/cut asset fields and keyframes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..manifest import CutI2VSpec, ProductionManifest
from . import fal_assets
from .fal_adapter import FalValidationError


class I2VAssetSpecError(FalValidationError):
    """Invalid manifest/cut asset reference before paid I2V (Gate 3 preflight)."""


def _keyframe_reference_path(
    root: Path,
    keyframe_paths: list[str],
    cut_index: int,
) -> str | None:
    rel = next((p for p in keyframe_paths if f"keyframe_cut_{cut_index}." in p), None)
    if rel is None and cut_index < len(keyframe_paths):
        rel = keyframe_paths[cut_index]
    if not rel:
        return None
    return rel


def validate_pending_i2v_asset_refs(
    *,
    manifest: ProductionManifest,
    pending_cuts: list[CutI2VSpec],
) -> None:
    """Validate symbolic asset handles for all uncached cuts before any paid I2V POST."""
    if not pending_cuts:
        return
    hero_handle = manifest.hero_asset_handle
    if hero_handle and fal_assets.get_registered_asset(hero_handle) is None:
        raise I2VAssetSpecError(f"unknown hero_asset_handle: {hero_handle!r}")


def resolve_i2v_fal_request_inputs(
    *,
    manifest: ProductionManifest,
    cut: CutI2VSpec,
    artifact_dir: Path,
    keyframe_paths: list[str],
) -> dict[str, Any]:
    """Build fal Queue/MCP payload fragments for one I2V cut."""
    inputs: dict[str, Any] = {}
    start_frame_asset_id = cut.start_frame_asset_id or cut.fal_asset_id or manifest.fal_asset_id
    character_id = cut.fal_character_id or manifest.fal_character_id
    hero_handle = manifest.hero_asset_handle

    start_image_url: str | None = None
    if start_frame_asset_id:
        start_image_url = fal_assets.resolve_start_frame_for_cut(
            hero_asset_handle=None,
            start_frame_asset_id=start_frame_asset_id,
            fallback_url=None,
        )
        inputs.update(fal_assets.build_fal_asset_ref(start_frame_asset_id))
        inputs["start_frame_asset_id"] = start_frame_asset_id
    elif hero_handle:
        reg = fal_assets.get_registered_asset(hero_handle)
        if reg is None:
            raise I2VAssetSpecError(f"unknown hero_asset_handle: {hero_handle!r}")
        start_image_url = reg.cdn_url
        inputs.update(fal_assets.build_fal_asset_ref(reg.asset_id))
        inputs["start_frame_asset_id"] = reg.asset_id
    elif character_id:
        inputs.update(fal_assets.build_fal_entity_ref(character_id, reference_index=0))
        inputs["fal_character_id"] = character_id

    if start_image_url:
        inputs["start_image_url"] = start_image_url

    reference_rel = _keyframe_reference_path(artifact_dir, keyframe_paths, cut.cut_index)
    if reference_rel:
        inputs["reference_image_path"] = reference_rel
        ref_path = artifact_dir / reference_rel
        if ref_path.is_file() and "start_image_url" not in inputs:
            # Offline keyframe JSON still names the local reference for executor adapters.
            inputs["reference_image_local"] = str(ref_path)

    if cut.fal_asset_id and "$fal_ref" not in inputs:
        inputs.update(fal_assets.build_fal_asset_ref(cut.fal_asset_id))
    if cut.fal_character_id and "fal_character_id" not in inputs:
        inputs["fal_character_id"] = cut.fal_character_id
        if "$fal_ref" not in inputs:
            inputs.update(fal_assets.build_fal_entity_ref(cut.fal_character_id))

    return inputs