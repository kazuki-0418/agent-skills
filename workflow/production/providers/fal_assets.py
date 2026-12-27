"""Canonical fal.ai Assets registry and ``$fal_ref`` payload helpers for canpitch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

FalRefKind = Literal["asset", "entity"]


@dataclass(frozen=True)
class RegisteredFalAsset:
    """A fal Asset registered for production (character + CDN still)."""

    handle: str
    character_id: str
    asset_id: str
    cdn_url: str
    tags: tuple[str, ...]


CANPITCH_FAL_ASSETS: dict[str, RegisteredFalAsset] = {
    "canpitch-hero-base": RegisteredFalAsset(
        handle="canpitch-hero-base",
        character_id="dcoe594regj51vi970q0",
        asset_id="dcoe55sregj520q96tc0",
        cdn_url=(
            "https://v3b.fal.media/files/b/0ab816a7/"
            "qW_Kv4TMLwftOOCRS3eAd_canpitch-hero-base.jpg"
        ),
        tags=("canpitch", "hero", "anime", "reel"),
    ),
    "canpitch-hero-wideeyes": RegisteredFalAsset(
        handle="canpitch-hero-wideeyes",
        character_id="dcoe59sregj6g32971eg",
        asset_id="dcoe56sregj5i9i96ue0",
        cdn_url=(
            "https://v3b.fal.media/files/b/0ab816a7/"
            "fTDMK62dN9k0l2otonBt6_canpitch-hero-wideeyes.jpg"
        ),
        tags=("canpitch", "hero", "anime", "reel"),
    ),
}


def get_registered_asset(handle: str) -> RegisteredFalAsset | None:
    return CANPITCH_FAL_ASSETS.get(handle.strip())


def list_registered_assets(*, tag: str | None = None) -> list[RegisteredFalAsset]:
    assets = list(CANPITCH_FAL_ASSETS.values())
    if tag is None:
        return assets
    needle = tag.strip().lower()
    return [a for a in assets if needle in a.tags]


def build_fal_asset_ref(asset_id: str) -> dict[str, Any]:
    return {"$fal_ref": {"kind": "asset", "id": asset_id}}


def build_fal_entity_ref(character_id: str, *, reference_index: int = 0) -> dict[str, Any]:
    return {
        "$fal_ref": {
            "kind": "entity",
            "id": character_id,
            "reference_index": reference_index,
        }
    }


def resolve_handle_cdn_url(handle: str) -> str:
    """CDN URL for Queue API ``start_image_url`` / ``image_urls``."""
    asset = get_registered_asset(handle)
    if asset is None:
        raise KeyError(f"unknown fal asset handle: {handle!r}")
    return asset.cdn_url


def resolve_handle_fal_ref(handle: str) -> dict[str, Any]:
    """``$fal_ref`` payload for fal MCP ``resolve_model_inputs``."""
    asset = get_registered_asset(handle)
    if asset is None:
        raise KeyError(f"unknown fal asset handle: {handle!r}")
    return build_fal_asset_ref(asset.asset_id)


def resolve_handle_entity_ref(handle: str, *, reference_index: int = 0) -> dict[str, Any]:
    asset = get_registered_asset(handle)
    if asset is None:
        raise KeyError(f"unknown fal asset handle: {handle!r}")
    return build_fal_entity_ref(asset.character_id, reference_index=reference_index)


def resolve_start_frame_for_cut(
    *,
    hero_asset_handle: str | None,
    start_frame_asset_id: str | None,
    fallback_url: str | None = None,
) -> str | None:
    """Pick a start still URL from manifest/cut asset fields."""
    if start_frame_asset_id:
        for reg in CANPITCH_FAL_ASSETS.values():
            if reg.asset_id == start_frame_asset_id:
                return reg.cdn_url
        raise KeyError(f"unknown start_frame_asset_id: {start_frame_asset_id!r}")
    if hero_asset_handle:
        return resolve_handle_cdn_url(hero_asset_handle)
    return fallback_url