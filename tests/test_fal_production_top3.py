"""fal.ai top-3 production features: batch/webhooks, assets, Gate 3 budget guard."""

from __future__ import annotations

import json
from io import BytesIO
from unittest.mock import patch

import pytest

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow.production.idempotency import IdempotencyCache
from workflow.production.manifest import ProductionManifest
from workflow.production.nodes import paid_generation_node
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.providers import fal_assets
from workflow.production.providers.constants import FAL_I2V_MODEL
from workflow.production.providers.cost import build_i2v_pricing_estimate_items
from workflow.production.providers.fal_adapter import (
    FalI2VBatchRequest,
    FalQueueAdapter,
    FalSubmitResponse,
    FalUnpriceableError,
    FalValidationError,
    estimate_cost_local,
    validate_webhook_url,
)
from workflow.production.providers.manifest_compat import coerce_production_manifest
from workflow.production.spec_rules import validate_and_build_manifest


def test_webhook_url_requires_https():
    assert validate_webhook_url("https://hooks.example.com/fal") == "https://hooks.example.com/fal"
    with pytest.raises(FalValidationError, match="https"):
        validate_webhook_url("http://insecure.example/hook")


def test_submit_appends_fal_webhook_query():
    adapter = FalQueueAdapter(api_key="test-key")
    captured: list[str] = []

    def _req(method, url, **kwargs):
        captured.append(url)
        return 200, {"request_id": "r1"}, {}

    with patch.object(adapter, "_request", side_effect=_req):
        adapter.submit("kling/v4/flash/image-to-video", {"prompt": "p"}, webhook_url="https://x/h")
    assert "fal_webhook=" in captured[0]
    assert captured[0].startswith("https://queue.fal.run/")


def test_submit_i2v_strips_image_url_from_extra():
    adapter = FalQueueAdapter(api_key="test-key")
    calls: list[dict] = []

    def _submit(_endpoint, payload, **kwargs):
        calls.append(dict(payload))
        return FalSubmitResponse(request_id="x", status_url=None, response_url=None, raw={})

    with patch.object(adapter, "submit", side_effect=_submit):
        adapter.submit_i2v(
            FAL_I2V_MODEL,
            prompt="ok",
            start_image_url="https://example.com/a.png",
            duration_sec=4,
            extra={"image_url": "https://stale.example/b.png", "seed": 1},
        )
    assert "image_url" not in calls[0]
    assert calls[0]["start_image_url"] == "https://example.com/a.png"
    assert calls[0]["seed"] == 1


def test_batch_rejects_more_than_16():
    adapter = FalQueueAdapter(api_key="test-key")
    reqs = [
        FalI2VBatchRequest(
            endpoint_id=FAL_I2V_MODEL,
            prompt="p",
            start_image_url="https://example.com/a.png",
            duration_sec=4,
        )
        for _ in range(17)
    ]
    with pytest.raises(FalValidationError, match="exceeds max_batch_size"):
        adapter.submit_i2v_batch(reqs)


def test_batch_validates_all_before_any_post():
    adapter = FalQueueAdapter(api_key="test-key")
    posts = {"n": 0}

    def _submit(*_a, **_k):
        posts["n"] += 1
        return FalSubmitResponse(request_id="x", status_url=None, response_url=None, raw={})

    with patch.object(adapter, "submit", side_effect=_submit):
        with pytest.raises(FalValidationError, match="batch validation failed"):
            adapter.submit_i2v_batch(
                [
                    FalI2VBatchRequest(
                        endpoint_id=FAL_I2V_MODEL,
                        prompt="ok",
                        start_image_url="https://example.com/a.png",
                        duration_sec=4,
                    ),
                    FalI2VBatchRequest(
                        endpoint_id=FAL_I2V_MODEL,
                        prompt="",
                        start_image_url="https://example.com/a.png",
                        duration_sec=4,
                    ),
                ]
            )
    assert posts["n"] == 0


def test_batch_partial_failure_preserves_successful_request_ids():
    adapter = FalQueueAdapter(api_key="test-key")
    counter = {"n": 0}

    def _submit2(endpoint_id, payload, **kwargs):
        counter["n"] += 1
        if counter["n"] == 2:
            from workflow.production.providers.fal_adapter import FalQueueError

            raise FalQueueError("simulated queue failure")
        rid = f"req-{counter['n']}"
        return FalSubmitResponse(request_id=rid, status_url=None, response_url=None, raw={"request_id": rid})

    with patch.object(adapter, "submit", side_effect=_submit2):
        results = adapter.submit_i2v_batch(
            [
                FalI2VBatchRequest(
                    endpoint_id=FAL_I2V_MODEL,
                    prompt="a",
                    start_image_url="https://example.com/1.png",
                    duration_sec=4,
                ),
                FalI2VBatchRequest(
                    endpoint_id=FAL_I2V_MODEL,
                    prompt="b",
                    start_image_url="https://example.com/2.png",
                    duration_sec=4,
                ),
                FalI2VBatchRequest(
                    endpoint_id=FAL_I2V_MODEL,
                    prompt="c",
                    start_image_url="https://example.com/3.png",
                    duration_sec=4,
                ),
            ],
            max_workers=3,
        )
    assert len(results) == 3
    assert results[0].ok and results[0].response and results[0].response.request_id == "req-1"
    assert not results[1].ok and results[1].error
    assert results[2].ok and results[2].response and results[2].response.request_id == "req-3"


def test_fal_assets_registry_and_fal_ref_builders():
    hero = fal_assets.get_registered_asset("canpitch-hero-base")
    assert hero is not None
    assert hero.asset_id == "dcoe55sregj520q96tc0"
    assert fal_assets.build_fal_asset_ref(hero.asset_id) == {
        "$fal_ref": {"kind": "asset", "id": hero.asset_id}
    }
    entity = fal_assets.build_fal_entity_ref(hero.character_id, reference_index=0)
    assert entity["$fal_ref"]["kind"] == "entity"
    assert fal_assets.resolve_handle_cdn_url("canpitch-hero-wideeyes").endswith(".jpg")
    assert fal_assets.resolve_handle_fal_ref("canpitch-hero-base")["$fal_ref"]["kind"] == "asset"


def test_manifest_accepts_optional_hero_asset_fields():
    manifest, errors = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert not errors and manifest is not None
    raw = manifest.model_dump()
    raw["hero_asset_handle"] = "canpitch-hero-base"
    raw["cuts"][0]["start_frame_asset_id"] = "dcoe55sregj520q96tc0"
    coerced = coerce_production_manifest(raw)
    loaded = ProductionManifest.model_validate(coerced)
    assert loaded.hero_asset_handle == "canpitch-hero-base"
    assert loaded.cuts[0].start_frame_asset_id == "dcoe55sregj520q96tc0"


def test_historical_manifest_without_asset_fields_still_loads():
    raw = {
        "spec_version": "2026-12-26",
        "format_type": "solo_pov",
        "single_voice_id": "voice",
        "require_video_call_join_sfx": True,
        "requires_one_cut_prototype": True,
        "prototype_cut_index": 0,
        "cuts": [
            {
                "cut_index": 0,
                "timing_sec": "0-3",
                "spoken_line": "a",
                "on_screen_text": "b",
                "buzzy_i2v_prompt": "Buzzy AI I2V legacy prompt",
                "motion_notes": "acting",
                "is_prototype_cut": True,
            }
        ],
        "expected_spoken_lines": ["hook"],
    }
    manifest = ProductionManifest.model_validate(coerce_production_manifest(raw))
    assert manifest.hero_asset_handle is None
    assert manifest.cuts[0].start_frame_asset_id is None


def test_parse_pricing_rejects_partial_estimate():
    from workflow.production.providers.fal_adapter import FalQueueAdapter

    with pytest.raises(FalUnpriceableError, match="partial"):
        FalQueueAdapter._parse_pricing_response(
            {
                "cost_total": 0.0,
                "per_request": [
                    {"endpoint_id": FAL_I2V_MODEL, "status": "partial", "cost_total": None}
                ],
            },
            expected_item_count=1,
        )


def test_parse_live_fal_pricing_response_cost_total_and_per_request():
    from workflow.production.providers.fal_adapter import FalQueueAdapter

    parsed = FalQueueAdapter._parse_pricing_response(
        {
            "cost_total": 2.46,
            "cost_subtotal": 2.46,
            "pricing_mode": "account",
            "status": "ok",
            "per_request": [
                {"endpoint_id": FAL_I2V_MODEL, "cost_total": 1.23, "status": "ok"},
                {"endpoint_id": FAL_I2V_MODEL, "cost_total": 1.23, "status": "ok"},
            ],
        }
    )
    assert parsed.total_cost_usd == pytest.approx(2.46)
    assert len(parsed.items) == 2
    assert parsed.items[0].cost_usd == pytest.approx(1.23)


def test_estimate_cost_local_and_api_parsing():
    items = build_i2v_pricing_estimate_items(
        endpoint_id=FAL_I2V_MODEL, duration_sec=4, count=2
    )
    local = estimate_cost_local(items)
    assert local.pricing_mode == "local_rates"
    assert local.total_cost_usd == pytest.approx(2 * 0.376)

    adapter = FalQueueAdapter(api_key="test-key")
    body = {
        "total_cost_usd": 2.46,
        "pricing_mode": "account",
        "status": "ok",
        "items": [
            {"endpoint_id": FAL_I2V_MODEL, "cost_usd": 1.23, "status": "ok"},
            {"endpoint_id": FAL_I2V_MODEL, "cost_usd": 1.23, "status": "ok"},
        ],
    }

    def _ok(_method, _url, **kwargs):
        return 200, body, {}

    with patch.object(adapter, "_request", side_effect=_ok):
        parsed = adapter.estimate_cost(items, account_pricing=True)
    assert parsed.total_cost_usd == pytest.approx(2.46)
    assert parsed.pricing_mode == "account"
    assert len(parsed.items) == 2


def test_gate3_budget_guard_blocks_before_paid_calls(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "max_run_budget_usd": 0.01,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    expensive = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(cost=10.0, calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    out = paid_generation_node(state, executors=expensive)
    assert out["outcome"] == "BUDGET_EXCEEDED"
    assert "pre-flight budget blocked" in out["failures"][0]["reason"]
    assert not calls


def test_gate3_concurrent_uncached_i2v(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []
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
    out = paid_generation_node(state, executors=ex, i2v_max_workers=2)
    assert out.get("next_node") == "post_render_qa_node"
    assert len(calls) == 2
    assert len(out.get("cut_video_paths") or []) == 2


def test_estimate_cost_expand_account_pricing_query():
    adapter = FalQueueAdapter(api_key="test-key")
    seen: list[str] = []

    def _req(method, url, **kwargs):
        seen.append(url)
        return (
            200,
            {
                "status": "ok",
                "total_cost_usd": 0.376,
                "items": [{"endpoint_id": FAL_I2V_MODEL, "cost_usd": 0.376, "status": "ok"}],
            },
            {},
        )

    with patch.object(adapter, "_request", side_effect=_req):
        adapter.estimate_cost(
            build_i2v_pricing_estimate_items(endpoint_id=FAL_I2V_MODEL, duration_sec=4, count=1),
            account_pricing=True,
        )
    assert "expand=account_pricing" in seen[0]


def test_submit_post_does_not_retry_on_5xx_with_webhook():
    adapter = FalQueueAdapter(api_key="test-key")
    import urllib.error

    calls = {"n": 0}

    def _urlopen(_req, timeout=0):
        calls["n"] += 1
        raise urllib.error.HTTPError(
            url="https://queue.fal.run/x?fal_webhook=https%3A%2F%2Fh",
            code=503,
            msg="Unavailable",
            hdrs=None,
            fp=BytesIO(b"down"),
        )

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        with pytest.raises(Exception):
            adapter.submit(
                "kling/v4/flash/image-to-video",
                {"prompt": "p"},
                webhook_url="https://h.example/cb",
            )
    assert calls["n"] == 1