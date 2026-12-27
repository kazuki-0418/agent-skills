"""fal.ai defaults, cost estimation, Gate 1 manifest, tags, and legacy manifest reading."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow.production.learning import build_production_tags, validate_production_tags
from workflow.production.manifest import ProductionManifest
from workflow.production.providers.constants import (
    FAL_I2V_DEFAULT_DURATION_SEC,
    FAL_I2V_MODEL,
    FAL_IMAGE_MODEL_EDIT,
    MediaProvider,
)
from workflow.production.providers.cost import estimate_i2v_clip_cost_usd, estimate_manifest_usd
from workflow.production.providers.fal_adapter import FalQueueAdapter, FalValidationError
from workflow.production.providers.manifest_compat import coerce_production_manifest
from workflow.production.spec_rules import validate_and_build_manifest


def test_gate1_default_manifest_uses_fal_models():
    manifest, errors = validate_and_build_manifest(
        REEL, pre_production_brief=CANPITCH_BRIEF, spec_profile="w53_plus"
    )
    assert not errors
    assert manifest is not None
    assert manifest.provider == "fal.ai"
    assert manifest.image_model == FAL_IMAGE_MODEL_EDIT
    assert manifest.video_model == FAL_I2V_MODEL
    assert FAL_I2V_MODEL in manifest.cuts[0].i2v_prompt
    assert manifest.default_i2v_duration_sec == FAL_I2V_DEFAULT_DURATION_SEC


def test_gate1_rejects_deprecated_buzzy_without_legacy_flag():
    manifest, errors = validate_and_build_manifest(
        REEL,
        pre_production_brief=CANPITCH_BRIEF,
        media_provider=MediaProvider.BUZZY,
    )
    assert manifest is None
    assert any("deprecated media provider" in e for e in errors)


def test_gate1_allows_legacy_buzzy_when_flagged():
    manifest, errors = validate_and_build_manifest(
        REEL,
        pre_production_brief=CANPITCH_BRIEF,
        media_provider=MediaProvider.BUZZY,
        allow_legacy_media_provider=True,
    )
    assert not errors
    assert manifest is not None
    assert manifest.provider == "buzzy"


def test_cost_estimation_verified_rates():
    assert estimate_i2v_clip_cost_usd(4) == pytest.approx(0.376)
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    est = estimate_manifest_usd(manifest)
    assert est["cut_count"] == 2.0
    assert est["i2v_clips_usd"] == pytest.approx(2 * 0.376)
    assert est["keyframes_usd"] == pytest.approx(2 * 0.040)


def test_coerce_historical_buzzy_manifest():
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
    coerced = coerce_production_manifest(raw)
    manifest = ProductionManifest.model_validate(coerced)
    assert manifest.cuts[0].i2v_prompt == "Buzzy AI I2V legacy prompt"
    assert manifest.cuts[0].buzzy_i2v_prompt == manifest.cuts[0].i2v_prompt
    assert manifest.provider == "buzzy"


def test_coerce_seedance_video_model_tag():
    raw = {
        "spec_version": "2026-12-26",
        "provider": "seedance",
        "video_model": "seedance-i2v",
        "format_type": "solo_pov",
        "single_voice_id": "voice",
        "require_video_call_join_sfx": False,
        "requires_one_cut_prototype": False,
        "prototype_cut_index": 0,
        "cuts": [
            {
                "cut_index": 0,
                "timing_sec": "0-3",
                "spoken_line": "a",
                "on_screen_text": "b",
                "i2v_prompt": "Seedance acting",
                "motion_notes": "acting",
            }
        ],
        "expected_spoken_lines": ["hook"],
    }
    manifest = ProductionManifest.model_validate(coerce_production_manifest(raw))
    assert manifest.provider == "seedance"
    assert manifest.video_model == "seedance-i2v"


def test_production_tags_include_fal_provider_fields():
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    state = {
        "draft": REEL,
        "artifact_dir": "/tmp/x",
        "production_manifest": manifest.model_dump() if manifest else {},
        "run_id": "run-fal-1",
        "outcome": "PASS",
    }
    tags = build_production_tags(state, thread_id="t-fal")
    assert tags["provider"] == "fal.ai"
    assert tags["video_model"] == FAL_I2V_MODEL
    assert tags["i2v_cut_count"] == 2
    assert tags["buzzy_cut_count"] == 2


def test_validate_production_tags_accepts_legacy_buzzy_cut_count_only():
    tags = validate_production_tags(
        {
            "run_id": "legacy-1",
            "buzzy_cut_count": 3,
            "provider": "buzzy",
        }
    )
    assert tags["i2v_cut_count"] == 3


def test_fal_adapter_validate_i2v_input_guard():
    adapter = FalQueueAdapter(api_key="test-key")
    with pytest.raises(FalValidationError, match="duration_sec"):
        adapter.validate_i2v_input(
            prompt="ok",
            image_url="https://example.com/a.png",
            duration_sec=2,
            resolution="720p",
        )


def test_fal_adapter_submit_maps_422_to_validation_error():
    from io import BytesIO
    import urllib.error

    adapter = FalQueueAdapter(api_key="test-key")

    def _urlopen(_req, timeout=0):
        raise urllib.error.HTTPError(
            url="https://queue.fal.run/x",
            code=422,
            msg="Unprocessable",
            hdrs=None,
            fp=BytesIO(b'{"detail":"invalid input"}'),
        )

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        with pytest.raises(FalValidationError):
            adapter.submit("kling/v4/flash/image-to-video", {"prompt": "p"})


def test_historical_w52_tags_file_roundtrip(tmp_path: Path):
    legacy = {
        "run_id": "w52-hist",
        "buzzy_cut_count": 1,
        "format_type": "solo_pov",
        "outcome": "PASS",
    }
    path = tmp_path / "w52.json"
    path.write_text(json.dumps(legacy), encoding="utf-8")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    tags = validate_production_tags(loaded)
    assert tags["buzzy_cut_count"] == 1
    assert tags["i2v_cut_count"] == 1