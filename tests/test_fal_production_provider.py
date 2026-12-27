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
from workflow.production.idempotency import IdempotencyCache
from workflow.production.nodes import paid_generation_node
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.providers.constants import (
    FAL_I2V_DEFAULT_DURATION_SEC,
    FAL_I2V_MODEL,
    FAL_IMAGE_MODEL_EDIT,
    LEGACY_I2V_MODEL_BUZZY,
    LEGACY_IMAGE_MODEL_BUZZY,
    MediaProvider,
)
from workflow.production.providers.cost import estimate_i2v_clip_cost_usd, estimate_manifest_usd
from workflow.production.providers.fal_adapter import (
    FalQueueAdapter,
    FalSubmitResponse,
    FalValidationError,
)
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
    assert manifest.video_model == LEGACY_I2V_MODEL_BUZZY
    assert "Buzzy AI" in manifest.cuts[0].i2v_prompt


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
    assert manifest.video_model == LEGACY_I2V_MODEL_BUZZY
    assert manifest.image_model == LEGACY_IMAGE_MODEL_BUZZY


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
    with pytest.raises(FalValidationError, match="duration must"):
        adapter.validate_i2v_input(
            prompt="ok",
            image_url="https://example.com/a.png",
            duration_sec=2,
            resolution="720p",
        )


def test_fal_adapter_validate_i2v_rejects_fractional_duration():
    adapter = FalQueueAdapter(api_key="test-key")
    with pytest.raises(FalValidationError, match="whole number"):
        adapter.validate_i2v_input(
            prompt="ok",
            start_image_url="https://example.com/a.png",
            duration_sec=3.5,
            resolution="720p",
        )


def test_fal_adapter_validate_i2v_canonical_start_image_url():
    adapter = FalQueueAdapter(api_key="test-key")
    fragment = adapter.validate_i2v_input(
        prompt="ok",
        start_image_url="https://example.com/a.png",
        duration_sec=4,
        resolution="720p",
    )
    assert fragment["start_image_url"].startswith("https://")
    assert fragment["duration"] == 4
    assert isinstance(fragment["duration"], int)


def test_fal_queue_app_path_truncates_endpoint():
    from workflow.production.providers.fal_adapter import queue_app_path

    assert queue_app_path("kling/v4/flash/image-to-video") == "kling/v4"


def test_fal_status_fallback_url_uses_owner_app():
    adapter = FalQueueAdapter(api_key="test-key")
    url = adapter._fallback_status_url("kling/v4/flash/image-to-video", "req-1")
    assert url == "https://queue.fal.run/kling/v4/requests/req-1/status"


def test_fal_submit_captures_polling_urls():
    adapter = FalQueueAdapter(api_key="test-key")
    body = {
        "request_id": "abc",
        "status_url": "https://queue.fal.run/kling/v4/requests/abc/status",
        "response_url": "https://queue.fal.run/kling/v4/requests/abc",
    }

    def _ok(_req, timeout=0):
        import io

        payload = json.dumps(body).encode("utf-8")

        class _Resp:
            status = 200
            headers = {}

            def read(self):
                return payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        return _Resp()

    with patch("urllib.request.urlopen", side_effect=_ok):
        resp = adapter.submit("kling/v4/flash/image-to-video", {"prompt": "p"})
    assert resp.request_id == "abc"
    assert resp.status_url == body["status_url"]
    assert resp.response_url == body["response_url"]


def test_fal_submit_post_does_not_retry_on_5xx():
    adapter = FalQueueAdapter(api_key="test-key")
    from io import BytesIO
    import urllib.error

    calls = {"n": 0}

    def _urlopen(_req, timeout=0):
        calls["n"] += 1
        raise urllib.error.HTTPError(
            url="https://queue.fal.run/x",
            code=503,
            msg="Unavailable",
            hdrs=None,
            fp=BytesIO(b"down"),
        )

    with patch("urllib.request.urlopen", side_effect=_urlopen):
        with pytest.raises(Exception):
            adapter.submit("kling/v4/flash/image-to-video", {"prompt": "p"})
    assert calls["n"] == 1


def test_legacy_buzzy_cache_hit_skips_paid_i2v(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    k0 = art / "keyframe_cut_0.json"
    k0.write_text("{}", encoding="utf-8")
    (art / "keyframe_cut_1.json").write_text("{}", encoding="utf-8")
    cache = IdempotencyCache(art / "idempotency")
    cut = manifest.cuts[0]
    from workflow.production.idempotency_keys import legacy_buzzy_i2v_paid_key
    from workflow.production.cli_support import keyframe_reference_hash

    ref = keyframe_reference_hash(art, ["keyframe_cut_0.json", "keyframe_cut_1.json"], 0)
    legacy_key = legacy_buzzy_i2v_paid_key(cache, cut=cut, reference_hash=ref)
    (art / "cut_0_i2v.mp4").write_bytes(b"FAKE")
    cache.put_completed(legacy_key, "cut_0_i2v.mp4")

    calls: list[str] = []
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    paid_generation_node(state, executors=ex)
    assert not any(c.startswith("i2v:0:") for c in calls)


def test_build_production_tags_coerces_legacy_manifest():
    raw_manifest = {
        "format_type": "solo_pov",
        "cuts": [
            {
                "cut_index": 0,
                "timing_sec": "0-3",
                "spoken_line": "a",
                "on_screen_text": "b",
                "buzzy_i2v_prompt": "Buzzy AI legacy",
                "motion_notes": "acting",
            }
        ],
        "expected_spoken_lines": ["hook"],
        "single_voice_id": "v",
        "require_video_call_join_sfx": True,
        "requires_one_cut_prototype": False,
        "prototype_cut_index": 0,
    }
    state = {
        "draft": REEL,
        "artifact_dir": "/tmp/x",
        "production_manifest": raw_manifest,
        "run_id": "legacy-tags",
        "outcome": "PASS",
    }
    tags = build_production_tags(state)
    assert tags["provider"] == "buzzy"
    assert tags["video_model"] == LEGACY_I2V_MODEL_BUZZY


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


def test_gate1_legacy_buzzy_alias_uses_legacy_models():
    manifest, errors = validate_and_build_manifest(
        REEL,
        pre_production_brief=CANPITCH_BRIEF,
        media_provider="buzzy ai",
        allow_legacy_media_provider=True,
    )
    assert not errors
    assert manifest is not None
    assert manifest.provider == "buzzy"
    assert manifest.video_model == LEGACY_I2V_MODEL_BUZZY
    assert "Buzzy AI" in manifest.cuts[0].i2v_prompt


def test_submit_i2v_extra_cannot_override_validated_fields():
    adapter = FalQueueAdapter(api_key="test-key")
    calls: list[dict] = []

    def _submit(_endpoint, payload, **_kwargs):
        calls.append(dict(payload))
        return FalSubmitResponse(
            request_id="x",
            status_url=None,
            response_url=None,
            raw={"request_id": "x"},
        )

    with patch.object(adapter, "submit", side_effect=_submit):
        adapter.submit_i2v(
            FAL_I2V_MODEL,
            prompt="ok",
            start_image_url="https://example.com/a.png",
            duration_sec=4,
            extra={"duration": 2, "start_image_url": "", "prompt": ""},
        )
    assert calls[0]["duration"] == 4
    assert calls[0]["start_image_url"] == "https://example.com/a.png"
    assert calls[0]["prompt"] == "ok"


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