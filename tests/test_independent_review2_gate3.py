"""Independent Review #2: Gate 3 pricing failures, asset preflight, pricing batching."""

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
    FalPricingEstimateResult,
    FalQueueAdapter,
    FalQueueError,
    FalUnpriceableError,
    FalValidationError,
)
from workflow.production.providers.gate3_pricing import gate3_i2v_estimate_usd
from workflow.production.providers.i2v_fal_inputs import resolve_i2v_fal_request_inputs
from workflow.production.providers.manifest_compat import coerce_production_manifest
from workflow.production.spec_rules import validate_and_build_manifest


def test_pricing_unavailable_when_item_unavailable_without_top_status():
    with pytest.raises(FalUnpriceableError, match="unavailable"):
        FalQueueAdapter._parse_pricing_response(
            {
                "cost_total": 1.0,
                "per_request": [
                    {"endpoint_id": "fal-ai/foo", "status": "unavailable", "cost_total": 1.0}
                ],
            },
            expected_item_count=1,
        )


def test_gate3_live_queue_error_becomes_unpriceable():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    adapter = FalQueueAdapter(api_key="k")

    def _boom(_items, account_pricing=True):
        raise FalQueueError("network down")

    adapter.pricing_estimator = _boom
    with pytest.raises(FalUnpriceableError, match="unavailable"):
        gate3_i2v_estimate_usd(manifest, 2, fal_adapter=adapter, use_live_pricing=True)


def test_paid_generation_pricing_unavailable_records_outcome(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []

    def _estimator(_manifest, _count):
        raise FalUnpriceableError("incomplete fal pricing estimate (status='partial')")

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
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(cost=1.0, calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    out = paid_generation_node(state, executors=ex, cost_estimator=_estimator)
    assert out["outcome"] == "PRICING_UNAVAILABLE"
    assert not calls


def test_external_fal_asset_id_builds_ref_without_registry(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    raw = manifest.model_dump()
    external_id = "external-asset-not-in-registry"
    raw["fal_asset_id"] = external_id
    loaded = ProductionManifest.model_validate(coerce_production_manifest(raw))
    inputs = resolve_i2v_fal_request_inputs(
        manifest=loaded,
        cut=loaded.cuts[0],
        artifact_dir=tmp_path,
        keyframe_paths=["keyframe_cut_0.json"],
    )
    assert inputs["$fal_ref"] == {"kind": "asset", "id": external_id}
    assert inputs["start_frame_asset_id"] == external_id


def test_unknown_hero_preflight_blocks_parallel_i2v(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    raw = manifest.model_dump()
    raw["hero_asset_handle"] = "bogus-hero-handle"
    manifest = ProductionManifest.model_validate(coerce_production_manifest(raw))

    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(cost=1.0, calls=calls),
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
    out = paid_generation_node(state, executors=ex, i2v_max_workers=4)
    assert out["outcome"] == "REJECTED_SPEC"
    assert not calls


def test_generation_fal_queue_error_is_max_retries_not_pricing(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    class QueueFailI2V(FakeI2VGenerator):
        def generate_clip(self, cut, *, artifact_dir, reference_hash, fal_request=None):
            raise FalQueueError("poll timeout")

    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=QueueFailI2V(cost=1.0),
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
    out = paid_generation_node(state, executors=ex)
    assert out["outcome"] == "MAX_RETRIES"
    assert "queue failure" in out["failures"][0]["reason"]


def test_generation_fal_validation_preserves_completed_cut_paths(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    class FlakyValidationI2V(FakeI2VGenerator):
        def generate_clip(self, cut, *, artifact_dir, reference_hash, fal_request=None):
            if cut.cut_index == 1:
                raise FalValidationError("fal 422 during generation")
            return super().generate_clip(
                cut,
                artifact_dir=artifact_dir,
                reference_hash=reference_hash,
                fal_request=fal_request,
            )

    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FlakyValidationI2V(cost=1.0),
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
    out = paid_generation_node(state, executors=ex, i2v_max_workers=1)
    assert out["outcome"] == "MAX_RETRIES"
    assert any("cut_0_i2v" in p for p in out["cut_video_paths"])


def test_gate3_chunks_live_pricing_above_20_items():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    adapter = FalQueueAdapter(api_key="test-key")
    chunk_sizes: list[int] = []

    def _estimate(items, account_pricing=True):
        chunk_sizes.append(len(items))
        return FalPricingEstimateResult(
            total_cost_usd=float(len(items)),
            items=(),
            pricing_mode="live_api",
            raw={},
        )

    adapter.pricing_estimator = _estimate
    total, source = gate3_i2v_estimate_usd(
        manifest, 21, fal_adapter=adapter, use_live_pricing=True
    )
    assert source == "live_api"
    assert chunk_sizes == [20, 1]
    assert total == pytest.approx(21.0)