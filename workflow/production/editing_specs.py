"""Layer 2 (retention_plan) and Layer 3 (edit_spec) production models + Remotion export."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NonBlank = Annotated[str, Field(min_length=1)]

TEMPO_BAND_SEC: dict[str, tuple[float, float]] = {
    "fast": (1.2, 2.2),
    "beat": (2.3, 3.5),
    "hold": (3.6, 5.0),
}

MAX_RETENTION_GAP_SEC = 3.0
HOOK_LATEST_START_SEC = 0.5
MAX_CTA_DURATION_SEC = 4.5
DEFAULT_FPS = 30

RetentionSegmentKind = Literal["hook", "body", "payoff", "cta"]
RetentionChannel = Literal["visual", "text", "audio"]


class RetentionPoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    at_sec: float = Field(ge=0.0)
    channel: RetentionChannel | None = None
    label: str | None = None


class HookTriad(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    visual_hook: RetentionPoint
    text_hook: RetentionPoint
    audio_hook: RetentionPoint


class RetentionSegment(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    kind: RetentionSegmentKind
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)
    points: list[RetentionPoint] = Field(default_factory=list)

    @model_validator(mode="after")
    def _end_after_start(self) -> RetentionSegment:
        if self.end_sec <= self.start_sec:
            raise ValueError("end_sec must be greater than start_sec")
        return self


class RetentionPlan(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    hook_triad: HookTriad
    segments: list[RetentionSegment] = Field(min_length=1)


TransitionType = Literal["hard_cut", "fade", "slide", "wipe"]
TransitionTiming = Literal["spring", "linear"]
TempoBand = Literal["fast", "beat", "hold"]
CameraMotionType = Literal["none", "punch_in", "slow_push", "impact_shake"]
TextAnimationPreset = Literal["spring_pop", "word_highlight", "inner_voice_fade", "punch_stamp"]
AudioCueKind = Literal["room_tone", "sfx", "bgm"]
AudioModelHint = Literal["elevenlabs_sfx_v3", "mirelo_sfx_v2"]


class TransitionSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    type: TransitionType
    timing: TransitionTiming
    duration_frames: int = Field(ge=0)

    @model_validator(mode="after")
    def _hard_cut_zero_frames(self) -> TransitionSpec:
        if self.type == "hard_cut" and self.duration_frames != 0:
            raise ValueError("hard_cut transitions must use duration_frames=0")
        if self.type != "hard_cut" and self.duration_frames <= 0:
            raise ValueError("non-hard_cut transitions require duration_frames > 0")
        return self


class CameraMotionSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    type: CameraMotionType = "none"
    intensity: float = Field(default=0.0, ge=0.0, le=1.0)


class TextAnimationSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    preset: TextAnimationPreset
    start_sec: float = Field(ge=0.0)
    end_sec: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _start_before_end(self) -> TextAnimationSpec:
        if self.start_sec >= self.end_sec:
            raise ValueError("text_animation requires 0 <= start_sec < end_sec")
        return self


class CutEditSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    cut_index: int = Field(ge=0)
    tempo_band: TempoBand
    duration_sec: float = Field(gt=0.0)
    transition_in: TransitionSpec
    camera_motion: CameraMotionSpec = Field(default_factory=CameraMotionSpec)
    text_animation: TextAnimationSpec | None = None
    mute_source_i2v_audio: bool = True
    require_video_sync_sfx: bool = False

    @model_validator(mode="after")
    def _duration_in_tempo_band(self) -> CutEditSpec:
        low, high = TEMPO_BAND_SEC[self.tempo_band]
        if self.duration_sec < low or self.duration_sec > high:
            raise ValueError(
                f"duration_sec {self.duration_sec} outside tempo_band {self.tempo_band!r} "
                f"range [{low}, {high}]"
            )
        return self


class AudioCueSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    kind: AudioCueKind
    cue_id: NonBlank
    prompt: NonBlank
    start_sec: float = Field(ge=0.0)
    duration_sec: float = Field(gt=0.0)
    loop: bool = False
    gain_db: float
    model_hint: AudioModelHint | None = None


class EditSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    fps: int = Field(default=DEFAULT_FPS, ge=1, le=120)
    cuts: list[CutEditSpec] = Field(min_length=1)
    audio_cues: list[AudioCueSpec] = Field(default_factory=list)


def _collect_retention_change_times(plan: RetentionPlan) -> list[float]:
    times: list[float] = [
        plan.hook_triad.visual_hook.at_sec,
        plan.hook_triad.text_hook.at_sec,
        plan.hook_triad.audio_hook.at_sec,
    ]
    for seg in plan.segments:
        times.append(seg.start_sec)
        for pt in seg.points:
            times.append(pt.at_sec)
            if pt.channel is not None:
                times.append(pt.at_sec)
    return sorted(set(times))


def validate_retention_plan(plan: RetentionPlan | None) -> list[str]:
    """Gate 1 deterministic checks for Layer 2 retention_plan."""
    if plan is None:
        return []
    errors: list[str] = []

    hook_segments = [s for s in plan.segments if s.kind == "hook"]
    if hook_segments:
        hook_start = min(s.start_sec for s in hook_segments)
        if hook_start > HOOK_LATEST_START_SEC:
            errors.append(
                f"retention_plan hook must start at or before {HOOK_LATEST_START_SEC}s, got {hook_start}s"
            )
    else:
        triad_start = min(
            plan.hook_triad.visual_hook.at_sec,
            plan.hook_triad.text_hook.at_sec,
            plan.hook_triad.audio_hook.at_sec,
        )
        if triad_start > HOOK_LATEST_START_SEC:
            errors.append(
                f"retention_plan hook triad must begin at or before {HOOK_LATEST_START_SEC}s"
            )

    cta_segments = [s for s in plan.segments if s.kind == "cta"]
    for cta in cta_segments:
        duration = cta.end_sec - cta.start_sec
        if duration > MAX_CTA_DURATION_SEC:
            errors.append(
                f"retention_plan cta duration {duration:.2f}s exceeds {MAX_CTA_DURATION_SEC}s cap"
            )

    change_times = _collect_retention_change_times(plan)
    if len(change_times) >= 2:
        for prev, nxt in zip(change_times, change_times[1:]):
            gap = nxt - prev
            if gap > MAX_RETENTION_GAP_SEC:
                errors.append(
                    f"retention_plan dead stretch {gap:.2f}s between {prev:.2f}s and {nxt:.2f}s "
                    f"(max {MAX_RETENTION_GAP_SEC}s)"
                )

    hook_end = 3.0
    for seg in plan.segments:
        if seg.kind == "hook":
            hook_end = max(hook_end, seg.end_sec)
    triad_in_hook = (
        plan.hook_triad.visual_hook.at_sec <= hook_end
        and plan.hook_triad.text_hook.at_sec <= hook_end
        and plan.hook_triad.audio_hook.at_sec <= hook_end
    )
    if not triad_in_hook:
        errors.append(
            "retention_plan hook segment missing hook triad channel "
            "(visual_hook, text_hook, audio_hook within hook window)"
        )

    return errors


def _sec_to_frames(sec: float, fps: int) -> int:
    return max(1, int(round(sec * fps)))


def export_remotion_timeline_props(manifest: Any) -> dict[str, Any]:
    """Frame-based JSON props for Remotion ``TransitionSeries`` consumption."""
    if manifest.edit_spec is None:
        raise ValueError("manifest.edit_spec is required for Remotion export")
    spec = manifest.edit_spec
    fps = spec.fps

    sequences: list[dict[str, Any]] = []
    transitions: list[dict[str, Any]] = []
    timeline_sec = 0.0

    for idx, cut_edit in enumerate(spec.cuts):
        duration_frames = _sec_to_frames(cut_edit.duration_sec, fps)
        manifest_cut = next((c for c in manifest.cuts if c.cut_index == cut_edit.cut_index), None)
        sequences.append(
            {
                "cutIndex": cut_edit.cut_index,
                "durationInFrames": duration_frames,
                "fromSec": timeline_sec,
                "i2vPrompt": manifest_cut.i2v_prompt if manifest_cut else None,
                "muteSourceI2vAudio": cut_edit.mute_source_i2v_audio,
                "cameraMotion": cut_edit.camera_motion.model_dump(),
                "textAnimation": (
                    cut_edit.text_animation.model_dump() if cut_edit.text_animation else None
                ),
                "requireVideoSyncSfx": cut_edit.require_video_sync_sfx,
            }
        )
        if idx > 0:
            tr = cut_edit.transition_in
            trans_frames = tr.duration_frames
            transitions.append(
                {
                    "presentation": tr.type,
                    "timing": tr.timing,
                    "durationInFrames": trans_frames,
                }
            )
            if trans_frames > 0:
                timeline_sec -= trans_frames / fps
        timeline_sec += cut_edit.duration_sec

    total_frames = _sec_to_frames(timeline_sec, fps)
    audio_cues = [
        {
            **cue.model_dump(),
            "startFrame": _sec_to_frames(cue.start_sec, fps),
            "durationFrames": _sec_to_frames(cue.duration_sec, fps),
        }
        for cue in spec.audio_cues
    ]

    return {
        "fps": fps,
        "durationInFrames": total_frames,
        "transitionSeries": {
            "sequences": sequences,
            "transitions": transitions,
        },
        "audioMix": {"cues": audio_cues},
        "forbiddenStaticSlideshow": manifest.forbidden_static_slideshow,
    }