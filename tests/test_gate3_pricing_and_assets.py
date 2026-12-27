"""Gate 3 live/local pricing, unpriceable guard, asset wiring, batch caps."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.manifest import ProductionManifest
from workflow.production.nodes import paid_generation_node
from workflow.production.providers.fal_adapter import (
    FAL_I2V_BATCH_MAX_ITEMS,
    FalQueueAdapter,
    FalUnpriceableError,
    FalValidationError,
)
from workflow.production.providers.fal_assets import CANPITCH_FAL_ASSETS
from workflow.production.providers.gate3_pricing import gate3_i2v_estimate_usd
from workflow.production.providers.i2v_fal_inputs import resolve_i2v_fal_request_inputs
from workflow.production.providers.manifest_compat import coerce_production_manifest
from workflow.production.spec_rules import validate_and_build_manifest


def test_gate3_live_pricing_when_fal_key_present():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    adapter = FalQueueAdapter(api_key="test-key")
    seen: list[str] = []

    def _estimate(items, account_pricing=True):
        seen.append("live")
        from workflow.production.providers.fal_adapter import FalPricingEstimateResult

        return FalPricingEstimateResult(
            total_cost_usd=0.75,
            items=(),
            pricing_mode="live_api",
            raw={},
        )

    adapter.pricing_estimator = _estimate
    with patch.dict(os.environ, {"FAL_KEY": "test-key"}, clear=False):
        total, source = gate3_i2v_estimate_usd(manifest, 2, fal_adapter=adapter)
    assert seen == ["live"]
    assert source == "live_api"
    assert total == 0.75


def test_gate3_ambient_fal_key_alone_uses_local_rates():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    with patch.dict(os.environ, {"FAL_KEY": "ambient-only"}, clear=False):
        total, source = gate3_i2v_estimate_usd(manifest, 2, fal_adapter=None)
    assert source == "local_rates"
    assert total == pytest.approx(2 * 0.376)


def test_gate3_live_pricing_batched_over_20_items():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    adapter = FalQueueAdapter(api_key="test-key")
    calls: list[int] = []

    def _estimate(items, account_pricing=True):
        calls.append(len(items))
        from workflow.production.providers.fal_adapter import FalPricingEstimateResult

        return FalPricingEstimateResult(
            total_cost_usd=float(len(items)) * 0.5,
            items=(),
            pricing_mode="live_api",
            raw={},
        )

    adapter.pricing_estimator = _estimate
    total, source = gate3_i2v_estimate_usd(
        manifest, 25, fal_adapter=adapter, use_live_pricing=True
    )
    assert source == "live_api"
    assert calls == [20, 5]
    assert total == pytest.approx(25 * 0.5)


def test_gate3_local_rates_without_fal_key():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    with patch.dict(os.environ, {}, clear=True):
        os.environ.pop("FAL_KEY", None)
        total, source = gate3_i2v_estimate_usd(manifest, 2, fal_adapter=None)
    assert source == "local_rates"
    assert total == pytest.approx(2 * 0.376)


def test_gate3_require_live_fails_without_key():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    with patch.dict(os.environ, {}, clear=True):
        os.environ.pop("FAL_KEY", None)
        with pytest.raises(FalUnpriceableError, match="FAL_KEY"):
            gate3_i2v_estimate_usd(manifest, 1, require_live_pricing=True)


def test_unpriceable_zero_total_raises():
    with pytest.raises(FalUnpriceableError):
        FalQueueAdapter._parse_pricing_response(
            {"status": "ok", "cost_total": 0.0, "per_request": []},
            expected_item_count=1,
        )


def test_max_batch_size_hard_cap():
    adapter = FalQueueAdapter(api_key="k")
    with pytest.raises(ValueError, match="hard cap"):
        adapter.submit_i2v_batch([], max_batch_size=FAL_I2V_BATCH_MAX_ITEMS + 1)


def test_i2v_fal_inputs_hero_handle_and_character(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    raw = manifest.model_dump()
    hero = CANPITCH_FAL_ASSETS["canpitch-hero-base"]
    raw["hero_asset_handle"] = "canpitch-hero-base"
    raw["cuts"][0]["fal_character_id"] = hero.character_id
    loaded = ProductionManifest.model_validate(coerce_production_manifest(raw))
    inputs = resolve_i2v_fal_request_inputs(
        manifest=loaded,
        cut=loaded.cuts[0],
        artifact_dir=tmp_path,
        keyframe_paths=["keyframe_cut_0.json"],
    )
    assert inputs["start_image_url"] == hero.cdn_url
    assert inputs["$fal_ref"]["kind"] == "asset"
    assert inputs["fal_character_id"] == hero.character_id


def test_paid_generation_passes_fal_request_to_executor(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    raw = manifest.model_dump()
    raw["hero_asset_handle"] = "canpitch-hero-base"
    manifest = ProductionManifest.model_validate(coerce_production_manifest(raw))

    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    i2v = FakeI2VGenerator(cost=1.0)
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=i2v,
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    paid_generation_node(state, executors=ex)
    assert i2v.fal_requests
    assert i2v.fal_requests[0]["start_image_url"].startswith("https://")


def test_paid_generation_unknown_hero_handle_rejected_spec(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    raw = manifest.model_dump()
    raw["hero_asset_handle"] = "not-a-real-handle"
    manifest = ProductionManifest.model_validate(coerce_production_manifest(raw))

    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    ex = default_fake_executors()
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    out = paid_generation_node(state, executors=ex)
    assert out["outcome"] == "REJECTED_SPEC"
    assert "unknown hero_asset_handle" in out["failures"][0]["reason"]