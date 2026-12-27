"""Three-layer production: retention_plan, edit_spec, fal audio, Gate 3/4 QA."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow.production.editing_specs import (
    AudioCueSpec,
    CameraMotionSpec,
    CutEditSpec,
    EditSpec,
    HookTriad,
    RetentionPlan,
    RetentionPoint,
    RetentionSegment,
    TextAnimationSpec,
    TransitionSpec,
    export_remotion_timeline_props,
    validate_retention_plan,
)
from workflow.production.idempotency import IdempotencyCache
from workflow.production.manifest import ProductionManifest
from workflow.production.providers.constants import FAL_SFX_MODEL, FAL_V2A_MODEL
from workflow.production.providers.cost import estimate_edit_spec_audio_usd
from workflow.production.providers.fal_adapter import FalQueueAdapter, FalQueueError, FalValidationError
from workflow.production.providers.gate3_pricing import gate3_i2v_estimate_usd
from workflow.production.qa import (
    check_no_extended_silence,
    check_required_sfx_present,
    check_source_i2v_audio_muted,
    parse_ffmpeg_silencedetect,
)
from workflow.production.spec_rules import validate_and_build_manifest


def _valid_hook_triad() -> HookTriad:
    return HookTriad(
        visual_hook=RetentionPoint(at_sec=0.0, channel="visual"),
        text_hook=RetentionPoint(at_sec=0.2, channel="text"),
        audio_hook=RetentionPoint(at_sec=0.4, channel="audio"),
    )


def _valid_retention_plan(*, cta_end: float = 12.0) -> RetentionPlan:
    return RetentionPlan(
        hook_triad=_valid_hook_triad(),
        segments=[
            RetentionSegment(kind="hook", start_sec=0.0, end_sec=3.0, points=[]),
            RetentionSegment(
                kind="body",
                start_sec=3.0,
                end_sec=9.0,
                points=[
                    RetentionPoint(at_sec=4.0, channel="visual"),
                    RetentionPoint(at_sec=7.0, channel="text"),
                ],
            ),
            RetentionSegment(kind="payoff", start_sec=9.0, end_sec=10.5, points=[]),
            RetentionSegment(kind="cta", start_sec=10.5, end_sec=cta_end, points=[]),
        ],
    )


def _base_cut_edit(
    cut_index: int = 0,
    *,
    duration: float = 2.0,
    transition_frames: int = 0,
    require_v2a: bool = False,
) -> CutEditSpec:
    return CutEditSpec(
        cut_index=cut_index,
        tempo_band="fast",
        duration_sec=duration,
        transition_in=TransitionSpec(type="hard_cut", timing="linear", duration_frames=transition_frames),
        camera_motion=CameraMotionSpec(type="punch_in", intensity=0.4),
        text_animation=TextAnimationSpec(preset="spring_pop", start_sec=0.1, end_sec=0.8),
        require_video_sync_sfx=require_v2a,
    )


def _manifest_with_layers() -> ProductionManifest:
    manifest, errors = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert not errors and manifest is not None
    return manifest.model_copy(
        update={
            "retention_plan": _valid_retention_plan(),
            "edit_spec": EditSpec(
                fps=30,
                cuts=[_base_cut_edit(0), _base_cut_edit(1, duration=2.1)],
                audio_cues=[
                    AudioCueSpec(
                        kind="sfx",
                        cue_id="video_call_join",
                        prompt="short video call connect chime",
                        start_sec=0.5,
                        duration_sec=0.35,
                        loop=False,
                        gain_db=-10.0,
                        model_hint="elevenlabs_sfx_v3",
                    ),
                    AudioCueSpec(
                        kind="room_tone",
                        cue_id="office_room",
                        prompt="quiet office air",
                        start_sec=0.0,
                        duration_sec=12.0,
                        loop=True,
                        gain_db=-30.0,
                        model_hint="elevenlabs_sfx_v3",
                    ),
                ],
            ),
        }
    )


def test_retention_plan_passes_gate1():
    plan = _valid_retention_plan()
    assert validate_retention_plan(plan) == []


def test_retention_plan_fails_on_dead_stretch():
    plan = _valid_retention_plan()
    plan.segments[1].points = [RetentionPoint(at_sec=3.5, channel="visual")]
    errors = validate_retention_plan(plan)
    assert any("dead stretch" in e for e in errors)


def test_retention_plan_fails_missing_hook_triad_in_window():
    plan = _valid_retention_plan()
    plan.hook_triad.visual_hook = RetentionPoint(at_sec=4.0, channel="visual")
    errors = validate_retention_plan(plan)
    assert any("hook triad" in e for e in errors)


def test_retention_plan_fails_cta_too_long():
    plan = _valid_retention_plan(cta_end=15.6)
    errors = validate_retention_plan(plan)
    assert any("cta duration" in e for e in errors)


def test_edit_spec_tempo_band_validation():
    with pytest.raises(ValueError, match="tempo_band"):
        _base_cut_edit(duration=5.5)


def test_edit_spec_hard_cut_requires_zero_transition_frames():
    with pytest.raises(ValueError, match="hard_cut"):
        CutEditSpec(
            cut_index=0,
            tempo_band="fast",
            duration_sec=2.0,
            transition_in=TransitionSpec(type="hard_cut", timing="linear", duration_frames=6),
        )


def test_remotion_export_transition_overlap():
    manifest = _manifest_with_layers()
    manifest.edit_spec.cuts[1].transition_in = TransitionSpec(
        type="fade", timing="spring", duration_frames=9
    )
    props = export_remotion_timeline_props(manifest)
    assert props["fps"] == 30
    assert len(props["transitionSeries"]["sequences"]) == 2
    assert props["transitionSeries"]["transitions"][0]["durationInFrames"] == 9
    # 2.0 + 2.1 - 9/30 = 3.8s timeline
    assert props["durationInFrames"] == int(round(3.8 * 30))


def test_gate1_backward_compatible_without_layers():
    manifest, errors = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert not errors
    assert manifest is not None
    assert manifest.retention_plan is None
    assert manifest.edit_spec is None
    ProductionManifest.model_validate(manifest.model_dump())


def test_fal_submit_sfx_validation_and_payload():
    adapter = FalQueueAdapter(api_key="k")
    with pytest.raises(FalValidationError):
        adapter.submit_sfx(prompt="", duration_sec=1.0)
    with pytest.raises(FalValidationError):
        adapter.submit_sfx(prompt="boom", duration_sec=31.0)
    payload = adapter.validate_sfx_input(prompt="whoosh", duration_sec=2.5, loop=True)
    assert payload == {"text": "whoosh", "duration_seconds": 2.5, "loop": True}


def test_fal_submit_video_to_audio_validation():
    adapter = FalQueueAdapter(api_key="k")
    with pytest.raises(FalValidationError):
        adapter.validate_video_to_audio_input(video_url="http://insecure.test/v.mp4")
    payload = adapter.validate_video_to_audio_input(
        video_url="https://cdn.example/clip.mp4", duration_sec=4.0
    )
    assert payload["video_url"].startswith("https://")
    assert payload["num_samples"] == 1
    assert payload["preserve_speech"] is False


def test_audio_cue_cache_key_idempotent(tmp_path):
    cache = IdempotencyCache(tmp_path / "idem")
    k1 = cache.audio_cue_key(model=FAL_SFX_MODEL, prompt="room", duration_sec=8.0, loop=True)
    k2 = cache.audio_cue_key(model=FAL_SFX_MODEL, prompt="room", duration_sec=8.0, loop=True)
    k3 = cache.audio_cue_key(model=FAL_SFX_MODEL, prompt="room", duration_sec=8.1, loop=True)
    assert k1 == k2
    assert k1 != k3
    cache.put_completed(k1, "audio/room.wav")
    assert cache.get(k1) == "audio/room.wav"


def test_gate3_pricing_includes_audio_and_mirelo(tmp_path):
    manifest = _manifest_with_layers()
    manifest.edit_spec.cuts[0].require_video_sync_sfx = True
    audio_usd = estimate_edit_spec_audio_usd(
        manifest.edit_spec, default_clip_sec=float(manifest.default_i2v_duration_sec)
    )
    assert audio_usd > 0
    total, source = gate3_i2v_estimate_usd(manifest, 2, fal_adapter=None)
    assert source == "local_rates"
    i2v_only = 2 * 0.376
    assert total == pytest.approx(i2v_only + audio_usd)


def test_silencedetect_parser_and_extended_silence_fail():
    stderr = """
[silencedetect @ 0x1] silence_start: 1.0
[silencedetect @ 0x1] silence_end: 1.8 | silence_duration: 0.800000
[silencedetect @ 0x1] silence_start: 3.0
[silencedetect @ 0x1] silence_end: 4.25 | silence_duration: 1.250000
"""
    intervals = parse_ffmpeg_silencedetect(stderr)
    assert len(intervals) == 2
    errors = check_no_extended_silence(intervals, max_silence_sec=1.0)
    assert len(errors) == 1
    assert "1.25" in errors[0]


def test_gate4_mute_and_missing_join_sfx():
    edit = EditSpec(fps=30, cuts=[_base_cut_edit(0)])
    edit.cuts[0].mute_source_i2v_audio = False
    assert check_source_i2v_audio_muted(edit)

    manifest = {"require_video_call_join_sfx": True}
    assert check_required_sfx_present(manifest, audio_tracks=[])

    manifest_ok = _manifest_with_layers().model_dump()
    tracks = [
        {"cue_id": "video_call_join", "start_sec": 0.52},
        {"cue_id": "office_room", "start_sec": 0.0},
    ]
    assert check_required_sfx_present(manifest_ok, tracks) == []


def test_fal_submit_no_post_retry_on_5xx():
    adapter = FalQueueAdapter(api_key="k")
    mock_request = MagicMock(side_effect=[(503, None, {})])
    with patch.object(adapter, "_request", mock_request):
        with pytest.raises(FalQueueError):
            adapter.submit(FAL_SFX_MODEL, {"text": "x", "duration_seconds": 1.0})
    assert mock_request.call_count == 1