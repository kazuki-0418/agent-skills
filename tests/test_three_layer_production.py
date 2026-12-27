"""Three-layer production: retention_plan, edit_spec, fal audio, Gate 3/4 QA."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow.production.audio_cues import produce_edit_spec_audio_cues
from workflow.production.budget import BudgetGuard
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
    cut_timeline_start_sec,
    export_remotion_timeline_props,
    validate_retention_plan,
)
from workflow.production.fal_clip_urls import (
    apply_i2v_fal_video_url_from_request,
    ensure_i2v_fal_url_sidecar,
    fal_video_url_cache_key,
    read_i2v_fal_video_url,
    write_i2v_fal_video_url,
)
from workflow.production.idempotency import IdempotencyCache
from workflow.production.manifest import ProductionManifest
from workflow.production.providers.constants import FAL_SFX_MODEL, FAL_V2A_MODEL
from workflow.production.providers.cost import estimate_edit_spec_audio_usd
from workflow.production.executors import ProductionExecutors, default_fake_executors
from workflow.production.nodes import paid_generation_node, post_render_qa_node, remotion_render_cache_key
from workflow.production.providers.fal_adapter import (
    FalPricingEstimateResult,
    FalQueueAdapter,
    FalQueueError,
    FalSubmitResponse,
    FalValidationError,
    FalUnpriceableError,
    estimate_cost_local,
)
from workflow.production.providers.gate3_pricing import gate3_i2v_estimate_usd
from workflow.production.qa import (
    MechanicalRenderVerifier,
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


def test_gate1_draft_accepts_retention_and_edit_spec_in_same_json():
    enriched = dict(REEL)
    enriched["retention_plan"] = _valid_retention_plan().model_dump()
    enriched["edit_spec"] = EditSpec(
        fps=30,
        cuts=[_base_cut_edit(0), _base_cut_edit(1, duration=2.1)],
    ).model_dump()
    manifest, errors = validate_and_build_manifest(enriched, pre_production_brief=CANPITCH_BRIEF)
    assert not errors
    assert manifest is not None
    assert manifest.retention_plan is not None
    assert manifest.edit_spec is not None


def test_remotion_export_start_frame_zero_at_t0():
    manifest = _manifest_with_layers()
    props = export_remotion_timeline_props(manifest)
    room = next(c for c in props["audioMix"]["cues"] if c["cue_id"] == "office_room")
    assert room["startFrame"] == 0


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


def test_cut_timeline_start_sec_honors_transition_overlap():
    manifest = _manifest_with_layers()
    manifest.edit_spec.cuts[1].transition_in.duration_frames = 9
    assert cut_timeline_start_sec(manifest, 0) == pytest.approx(0.0)
    assert cut_timeline_start_sec(manifest, 1) == pytest.approx(2.0 - 9 / 30)


def test_v2a_cache_key_includes_clip_bytes(tmp_path: Path):
    cache = IdempotencyCache(tmp_path / "idem")
    clip = tmp_path / "cut_0_i2v.mp4"
    clip.write_bytes(b"v1")
    h1 = clip.read_bytes()
    from workflow.production.idempotency import bytes_sha256

    k1 = cache.audio_cue_key(
        model=FAL_V2A_MODEL,
        prompt="v2a_cut_0",
        duration_sec=2.0,
        loop=False,
        reference_hash=bytes_sha256(h1),
    )
    clip.write_bytes(b"v2")
    k2 = cache.audio_cue_key(
        model=FAL_V2A_MODEL,
        prompt="v2a_cut_0",
        duration_sec=2.0,
        loop=False,
        reference_hash=bytes_sha256(clip.read_bytes()),
    )
    assert k1 != k2


def test_produce_v2a_submits_and_places_on_timeline(tmp_path: Path):
    art = tmp_path / "art"
    art.mkdir()
    manifest = _manifest_with_layers()
    manifest.edit_spec.cuts[0].require_video_sync_sfx = True
    clip = art / "cut_0_i2v.mp4"
    clip.write_bytes(b"clip-bytes")
    write_i2v_fal_video_url(clip, "https://cdn.example/cut0.mp4")
    v2a_submits: list[dict] = []
    adapter = FalQueueAdapter(api_key="k")
    adapter.submit_sfx = lambda **kw: FalSubmitResponse(  # type: ignore[method-assign]
        request_id="sfx", status_url=None, response_url=None, raw={}
    )
    adapter.submit_video_to_audio = lambda **kw: (  # type: ignore[method-assign]
        v2a_submits.append(kw)
        or FalSubmitResponse(request_id="v2a", status_url=None, response_url=None, raw={})
    )
    budget = BudgetGuard(max_credits=100.0, credits_spent=0.0, per_cut_retry_limit=3)
    cache = IdempotencyCache(art / "idem")
    tracks = produce_edit_spec_audio_cues(
        manifest,
        artifact_dir=art,
        cache=cache,
        budget=budget,
        fal_adapter=adapter,
        cut_paths_by_index={0: clip},
    )
    assert len(v2a_submits) == 1
    assert v2a_submits[0]["video_url"].startswith("https://")
    v2a_track = next(t for t in tracks if t["cue_id"] == "mirelo_v2a_cut_0")
    assert v2a_track["start_sec"] == pytest.approx(cut_timeline_start_sec(manifest, 0))
    assert read_i2v_fal_video_url(clip) == "https://cdn.example/cut0.mp4"


def test_preexisting_sidecar_url_is_stored_in_idempotency_cache(tmp_path: Path):
    cache = IdempotencyCache(tmp_path / "idem")
    clip = tmp_path / "cut_0_i2v.mp4"
    clip.write_bytes(b"clip")
    write_i2v_fal_video_url(clip, "https://cdn.example/preexisting.mp4")
    url = ensure_i2v_fal_url_sidecar(cache, write_key="wk-sidecar", clip_path=clip)
    assert url == "https://cdn.example/preexisting.mp4"
    assert cache.get(fal_video_url_cache_key("wk-sidecar")) == "https://cdn.example/preexisting.mp4"


def test_fal_request_url_overrides_stale_sidecar(tmp_path: Path):
    clip = tmp_path / "cut_0_i2v.mp4"
    clip.write_bytes(b"v2")
    write_i2v_fal_video_url(clip, "https://cdn.example/stale.mp4")
    url = apply_i2v_fal_video_url_from_request(
        clip, {"fal_video_url": "https://cdn.example/fresh.mp4"}
    )
    assert url == "https://cdn.example/fresh.mp4"
    assert read_i2v_fal_video_url(clip) == "https://cdn.example/fresh.mp4"


def test_ensure_i2v_sidecar_from_fal_request_and_cache(tmp_path: Path):
    cache = IdempotencyCache(tmp_path / "idem")
    clip = tmp_path / "cut_0_i2v.mp4"
    clip.write_bytes(b"clip")
    url = ensure_i2v_fal_url_sidecar(
        cache,
        write_key="wk0",
        clip_path=clip,
        fal_request={"fal_video_url": "https://cdn.example/from-request.mp4"},
    )
    assert url == "https://cdn.example/from-request.mp4"
    clip.unlink()
    clip.write_bytes(b"regenerated")
    cache.put_completed(fal_video_url_cache_key("wk0"), "https://cdn.example/from-request.mp4")
    restored = ensure_i2v_fal_url_sidecar(cache, write_key="wk0", clip_path=clip)
    assert restored == "https://cdn.example/from-request.mp4"
    assert read_i2v_fal_video_url(clip) == "https://cdn.example/from-request.mp4"


def test_live_i2v_executor_url_on_request_enables_v2a(tmp_path: Path):
    class UrlOnlyI2V:
        def generate_clip(self, cut, *, artifact_dir, reference_hash, fal_request=None):
            path = artifact_dir / f"cut_{cut.cut_index}_i2v.mp4"
            path.write_bytes(b"LIVE")
            assert fal_request is not None
            fal_request["fal_video_url"] = f"https://fal.cdn.example/cut_{cut.cut_index}.mp4"
            return path

        def credit_cost(self) -> float:
            return 1.0

    art = tmp_path / "art"
    art.mkdir()
    manifest = _manifest_with_layers()
    manifest.edit_spec.cuts[0].require_video_sync_sfx = True
    for name in ("keyframe_cut_0.json", "keyframe_cut_1.json"):
        (art / name).write_text(
            json.dumps({"safe_zone_ok": True, "safe_zone_samples": {"0.0": True}}),
            encoding="utf-8",
        )
    base = default_fake_executors()
    ex = ProductionExecutors(
        keyframes=base.keyframes,
        prototype=base.prototype,
        i2v=UrlOnlyI2V(),
        voice=base.voice,
        remotion=base.remotion,
    )
    v2a_submits: list[dict] = []
    adapter = FalQueueAdapter(api_key="k")
    adapter.pricing_estimator = lambda items, account_pricing=True: estimate_cost_local(items)
    adapter.submit_sfx = lambda **kw: FalSubmitResponse(  # type: ignore[method-assign]
        request_id="sfx", status_url=None, response_url=None, raw={}
    )
    adapter.submit_video_to_audio = lambda **kw: (  # type: ignore[method-assign]
        v2a_submits.append(kw)
        or FalSubmitResponse(request_id="v2a", status_url=None, response_url=None, raw={})
    )
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 3,
        "paid_retry_counts": {},
        "cut_video_paths": [],
        "max_run_budget_usd": 50.0,
    }
    out = paid_generation_node(state, executors=ex, fal_adapter=adapter)
    assert out.get("rendered_mp4_path"), out
    assert v2a_submits
    assert v2a_submits[0]["video_url"].startswith("https://fal.cdn.example/")


def test_fake_i2v_writes_fal_url_sidecar(tmp_path: Path):
    manifest = _manifest_with_layers()
    ex = default_fake_executors().i2v
    cut = manifest.cuts[0]
    path = ex.generate_clip(cut, artifact_dir=tmp_path, reference_hash="abc" * 8)
    url = read_i2v_fal_video_url(path)
    assert url and url.startswith("https://")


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


def test_silencedetect_trailing_open_silence():
    stderr = "[silencedetect @ 0x1] silence_start: 10.0\n"
    intervals = parse_ffmpeg_silencedetect(stderr, file_duration_sec=12.5)
    assert len(intervals) == 1
    assert intervals[0][2] == pytest.approx(2.5)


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


def test_gate4_fails_when_audio_tracks_sidecar_missing(tmp_path: Path):
    manifest = _manifest_with_layers().model_dump()
    errors = check_required_sfx_present(manifest, None)
    assert any("audio_tracks sidecar absent" in e for e in errors)
    assert any("video_call_join" in e for e in errors)
    assert any("office_room" in e for e in errors)

    manifest_v2a = _manifest_with_layers()
    manifest_v2a.edit_spec.cuts[0].require_video_sync_sfx = True
    errors_v2a = check_required_sfx_present(manifest_v2a.model_dump(), None)
    assert any("mirelo_v2a_cut_0" in e for e in errors_v2a)


def test_gate4_requires_mirelo_track_in_sidecar():
    manifest = _manifest_with_layers()
    manifest.edit_spec.cuts[0].require_video_sync_sfx = True
    manifest_dict = manifest.model_dump()
    tracks = [{"cue_id": "video_call_join"}, {"cue_id": "office_room"}]
    errors = check_required_sfx_present(manifest_dict, tracks)
    assert any("mirelo_v2a_cut_0" in e for e in errors)
    tracks.append({"cue_id": "mirelo_v2a_cut_0"})
    assert check_required_sfx_present(manifest_dict, tracks) == []


def test_remotion_render_cache_key_includes_edit_spec_and_audio_mix(tmp_path: Path):
    cache = IdempotencyCache(tmp_path / "idem")
    manifest = _manifest_with_layers()
    base = remotion_render_cache_key(
        cache,
        manifest,
        voice_rel="voice_track.mp3",
        cut_paths=["a.mp4", "b.mp4"],
        audio_mix_meta=[
            {"cue_id": "video_call_join", "artifact_path": "audio/join.wav"},
        ],
    )
    other = manifest.model_copy(deep=True)
    other.edit_spec.audio_cues[0].prompt = "different chime"
    changed = remotion_render_cache_key(
        cache,
        other,
        voice_rel="voice_track.mp3",
        cut_paths=["a.mp4", "b.mp4"],
        audio_mix_meta=[
            {"cue_id": "video_call_join", "artifact_path": "audio/join.wav"},
        ],
    )
    assert base != changed
    path_variant = remotion_render_cache_key(
        cache,
        manifest,
        voice_rel="voice_track.mp3",
        cut_paths=["a.mp4", "b.mp4"],
        audio_mix_meta=[
            {"cue_id": "video_call_join", "artifact_path": "audio/join2.wav"},
        ],
    )
    assert base != path_variant


def test_build_production_graph_forwards_fal_adapter():
    from functools import partial
    from unittest.mock import patch

    from langgraph.checkpoint.memory import MemorySaver

    from workflow.production import graph as graph_mod
    from workflow.production.nodes import paid_generation_node

    adapter = FalQueueAdapter(api_key="k")
    captured: list[tuple] = []

    def capture_partial(func, *args, **kwargs):
        captured.append((func, kwargs))
        return partial(func, *args, **kwargs)

    with patch.object(graph_mod, "partial", side_effect=capture_partial):
        graph_mod.build_production_graph(
            executors=default_fake_executors(),
            fal_adapter=adapter,
            checkpointer=MemorySaver(),
        )
    paid = [kw for func, kw in captured if func is paid_generation_node]
    assert paid and paid[0].get("fal_adapter") is adapter


def test_hook_triad_requires_explicit_channels():
    with pytest.raises(ValidationError, match="visual_hook.channel is required"):
        HookTriad(
            visual_hook=RetentionPoint(at_sec=0.0),
            text_hook=RetentionPoint(at_sec=0.2, channel="text"),
            audio_hook=RetentionPoint(at_sec=0.4, channel="audio"),
        )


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


def test_gate3_live_pricing_audio_not_double_counted():
    manifest = _manifest_with_layers()
    adapter = FalQueueAdapter(api_key="k")

    def _estimate(items, account_pricing=True):
        return FalPricingEstimateResult(
            total_cost_usd=0.25 * len(items),
            items=(),
            pricing_mode="live_api",
            raw={},
        )

    adapter.pricing_estimator = _estimate
    total, source = gate3_i2v_estimate_usd(
        manifest, 2, fal_adapter=adapter, use_live_pricing=True
    )
    assert source == "live_api"
    # 2 I2V + 2 audio cues (no v2a): 4 * 0.25
    assert total == pytest.approx(1.0)


def test_gate3_live_audio_pricing_fail_closed():
    manifest = _manifest_with_layers()
    adapter = FalQueueAdapter(api_key="k")
    calls = {"n": 0}

    def _estimate(items, account_pricing=True):
        calls["n"] += 1
        if calls["n"] == 1:
            return FalPricingEstimateResult(
                total_cost_usd=0.5, items=(), pricing_mode="live_api", raw={}
            )
        raise FalQueueError("audio pricing 503")

    adapter.pricing_estimator = _estimate
    with pytest.raises(FalUnpriceableError, match="audio pricing"):
        gate3_i2v_estimate_usd(manifest, 2, fal_adapter=adapter, use_live_pricing=True)


def test_e2e_edit_spec_gate3_render_and_gate4_qa(tmp_path: Path):
    art = tmp_path / "art"
    art.mkdir()
    manifest = _manifest_with_layers()
    for name in ("keyframe_cut_0.json", "keyframe_cut_1.json"):
        (art / name).write_text(
            json.dumps(
                {
                    "safe_zone_ok": True,
                    "safe_zone_samples": {"0.0": True, "1.0": True, "3.0": True},
                }
            ),
            encoding="utf-8",
        )
    state: dict = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 3,
        "paid_retry_counts": {},
        "cut_video_paths": [],
        "max_run_budget_usd": 50.0,
    }
    sfx_submits: list[dict] = []
    adapter = FalQueueAdapter(api_key="k")
    adapter.pricing_estimator = lambda items, account_pricing=True: estimate_cost_local(items)
    adapter.submit_sfx = lambda **kwargs: (  # type: ignore[method-assign]
        sfx_submits.append(kwargs)
        or FalSubmitResponse(request_id="r1", status_url=None, response_url=None, raw={})
    )

    state.update(
        paid_generation_node(state, executors=default_fake_executors(), fal_adapter=adapter)
    )
    assert state.get("rendered_mp4_path"), f"outcome={state.get('outcome')} failures={state.get('failures')}"
    render_path = art / str(state["rendered_mp4_path"])
    meta = json.loads(render_path.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert meta.get("audio_tracks")
    assert len(meta["audio_tracks"]) >= 2
    assert (art / "remotion_timeline.json").is_file()
    assert len(sfx_submits) == 2

    sfx_submits.clear()
    state2 = dict(state)
    state2["credits_spent"] = state.get("credits_spent", 0)
    state2.update(
        paid_generation_node(state2, executors=default_fake_executors(), fal_adapter=adapter)
    )
    assert not sfx_submits

    qa_state = {**state}
    qa_state.update(post_render_qa_node(qa_state))
    qa = qa_state
    assert qa["qa_passed"] is True


def test_edit_spec_qa_fails_without_ffmpeg(tmp_path: Path, monkeypatch):
    art = tmp_path / "art"
    art.mkdir()
    mp4 = art / "final.mp4"
    mp4.write_bytes(b"x")
    meta = {"width": 1080, "height": 1920, "duration_sec": 10.0, "has_audio": True}
    mp4.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    manifest = _manifest_with_layers().model_dump()
    monkeypatch.setattr("workflow.production.qa.shutil.which", lambda _: None)
    errors = MechanicalRenderVerifier().verify(
        mp4_path=mp4,
        artifact_dir=art,
        manifest=manifest,
        keyframe_paths=[],
        expected_lines=manifest.get("expected_spoken_lines") or [],
    )
    assert any("ffmpeg required" in e for e in errors)


def test_fal_submit_no_post_retry_on_5xx():
    adapter = FalQueueAdapter(api_key="k")
    mock_request = MagicMock(side_effect=[(503, None, {})])
    with patch.object(adapter, "_request", mock_request):
        with pytest.raises(FalQueueError):
            adapter.submit(FAL_SFX_MODEL, {"text": "x", "duration_seconds": 1.0})
    assert mock_request.call_count == 1