"""Structured per-cut production manifest emitted by Gate 1."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator

from .providers.constants import (
    FAL_I2V_DEFAULT_DURATION_SEC,
    FAL_I2V_MAX_DURATION_SEC,
    FAL_I2V_MIN_DURATION_SEC,
    FAL_I2V_MODEL,
    FAL_IMAGE_MODEL_EDIT,
    SPEC_VERSION,
    default_media_provider,
)
from .editing_specs import EditSpec, RetentionPlan
from .providers.manifest_compat import coerce_cut_spec

NonBlank = Annotated[str, Field(min_length=1)]


class CutI2VSpec(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True, populate_by_name=True)

    cut_index: int = Field(ge=0)
    timing_sec: NonBlank
    spoken_line: NonBlank
    on_screen_text: NonBlank
    i2v_prompt: NonBlank = Field(
        validation_alias=AliasChoices("i2v_prompt", "buzzy_i2v_prompt"),
        description="fal.ai Kling I2V prompt including gaze, head, and shoulder motion",
    )
    reference_image_required: bool = True
    is_prototype_cut: bool = False
    motion_notes: NonBlank = Field(
        description="Emotion-driven acting: eyes, head, shoulders; lip-sync must not override expression"
    )
    start_frame_asset_id: str | None = Field(
        default=None,
        description="Optional fal Asset id for this cut's start still (registry lookup)",
    )
    fal_asset_id: str | None = Field(
        default=None,
        description="Optional fal Asset id (alias of start_frame when set alone)",
    )
    fal_character_id: str | None = Field(
        default=None,
        description="Optional fal character/entity id for $fal_ref entity payloads",
    )

    @property
    def buzzy_i2v_prompt(self) -> str:
        """Deprecated alias retained for historical winners and W52/W53 #1 records."""
        return self.i2v_prompt

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_prompt(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return coerce_cut_spec(data)
        return data


class ProductionManifest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    spec_version: NonBlank = SPEC_VERSION
    provider: NonBlank = Field(default_factory=lambda: default_media_provider().value)
    image_model: NonBlank = FAL_IMAGE_MODEL_EDIT
    video_model: NonBlank = FAL_I2V_MODEL
    default_i2v_duration_sec: float = Field(
        default=FAL_I2V_DEFAULT_DURATION_SEC,
        ge=FAL_I2V_MIN_DURATION_SEC,
        le=FAL_I2V_MAX_DURATION_SEC,
    )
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
    hero_asset_handle: str | None = Field(
        default=None,
        description="Optional registered fal hero handle (e.g. canpitch-hero-base)",
    )
    fal_asset_id: str | None = Field(
        default=None,
        description="Manifest-level default fal Asset id for I2V start frames",
    )
    fal_character_id: str | None = Field(
        default=None,
        description="Manifest-level default fal character/entity id",
    )
    audio_soundscape: dict[str, Any] | None = None
    retention_plan: RetentionPlan | None = None
    edit_spec: EditSpec | None = None
    made_with_ai_required: bool = True
    cuts: list[CutI2VSpec] = Field(min_length=1)
    expected_spoken_lines: list[NonBlank] = Field(min_length=1)

    @field_validator("provider")
    @classmethod
    def _provider_non_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("provider must be non-empty")
        return value.strip()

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