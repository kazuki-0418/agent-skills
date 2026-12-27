"""Structured per-cut production manifest emitted by Gate 1."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

NonBlank = Annotated[str, Field(min_length=1)]


class CutI2VSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    cut_index: int = Field(ge=0)
    timing_sec: NonBlank
    spoken_line: NonBlank
    on_screen_text: NonBlank
    buzzy_i2v_prompt: NonBlank = Field(
        description="Buzzy AI image-to-video prompt including gaze, head, and shoulder motion"
    )
    reference_image_required: bool = True
    is_prototype_cut: bool = False
    motion_notes: NonBlank = Field(
        description="Emotion-driven acting: eyes, head, shoulders; lip-sync must not override expression"
    )


class ProductionManifest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    spec_version: NonBlank = "2026-12-26"
    format_type: NonBlank
    single_voice_id: NonBlank = Field(description="One ElevenLabs voice id for JP and EN lines")
    require_video_call_join_sfx: bool = Field(
        description="0.5s video-call join SFX in the opening scene (W53+)"
    )
    requires_one_cut_prototype: bool
    prototype_cut_index: int = Field(ge=0)
    require_i2v_acting_clips: bool = True
    forbidden_static_slideshow: bool = True
    safe_zone_1080x1920: bool = True
    visual_rules: NonBlank | None = Field(
        default=None,
        description="Locked wardrobe/hair/setting across I2V cuts",
    )
    max_i2v_retries_per_cut: int = Field(default=3, ge=1, le=10)
    audio_soundscape: dict[str, Any] | None = None
    made_with_ai_required: bool = True
    cuts: list[CutI2VSpec] = Field(min_length=1)
    expected_spoken_lines: list[NonBlank] = Field(min_length=1)

    @model_validator(mode="after")
    def _prototype_marked(self) -> ProductionManifest:
        if not self.cuts:
            return self
        marked = [c for c in self.cuts if c.is_prototype_cut]
        if self.requires_one_cut_prototype and len(marked) != 1:
            raise ValueError("exactly one cut must be is_prototype_cut when requires_one_cut_prototype")
        if marked and marked[0].cut_index != self.prototype_cut_index:
            raise ValueError("prototype_cut_index must match the cut marked is_prototype_cut")
        return self