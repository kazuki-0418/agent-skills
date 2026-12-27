"""Validated shapes for production_tags and post-publish metrics."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def normalize_skip_rate(value: float) -> float:
    """Return skip_rate in 0..1 fraction."""
    if value < 0 or value > 100:
        raise ValueError("skip_rate must be between 0 and 1, or 0 and 100 (percent)")
    if value > 1.0:
        return value / 100.0
    return float(value)


class PostPublishMetrics(BaseModel):
    model_config = ConfigDict(extra="allow")

    run_id: str | None = None
    views: int = Field(ge=0)
    skip_rate: float
    avg_watch_sec: float | None = Field(default=None, ge=0)
    saves: int | None = Field(default=None, ge=0)
    duration_sec: float | None = Field(default=None, ge=0)

    @field_validator("skip_rate")
    @classmethod
    def _skip_in_range(cls, value: float) -> float:
        normalize_skip_rate(value)
        return value

    @field_validator("views", mode="before")
    @classmethod
    def _views_int(cls, value: Any) -> int:
        if isinstance(value, bool):
            raise ValueError("views must be a non-negative integer")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("views must be a non-negative integer") from exc

    def skip_rate_fraction(self) -> float:
        return normalize_skip_rate(self.skip_rate)


class VisualBreakdown6Items(BaseModel):
    """Six vertical 9:16 directing axes for winners and competitor breakdowns."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    pacing: str = Field(min_length=1, description="カット尺のリズム")
    framing_z_axis: str = Field(min_length=1, description="ショットサイズと Z 軸")
    eyeline_reaction: str = Field(min_length=1, description="視線とリアクション")
    vertical_stack: str = Field(min_length=1, description="縦配置: 目・主役・字幕")
    audio_silence: str = Field(min_length=1, description="音と間の設計")
    emotional_peak: str = Field(
        min_length=1,
        description="視聴者の心が動いた瞬間＋コメント根拠",
    )


class ProductionTagsRecord(BaseModel):
    model_config = ConfigDict(extra="allow")

    run_id: str = Field(min_length=1)
    thread_id: str | None = None
    week_id: str | None = None
    format_type: str | None = None
    hook_archetype: str | None = None
    has_on_screen_hook_text: bool = False
    duration_sec: float | None = Field(default=None, ge=0)
    provider: str | None = None
    image_model: str | None = None
    video_model: str | None = None
    i2v_cut_count: int = Field(default=0, ge=0)
    buzzy_cut_count: int = Field(default=0, ge=0)
    ending_cta_type: str | None = None
    winner_log: str | None = None
    outcome: str | None = None
    recorded_at: str | None = None
    visual_breakdown: VisualBreakdown6Items | None = None

    @field_validator("i2v_cut_count", "buzzy_cut_count", mode="before")
    @classmethod
    def _cut_count(cls, value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("cut_count must be a non-negative integer") from exc

    @model_validator(mode="after")
    def _sync_legacy_cut_count(self) -> ProductionTagsRecord:
        if self.i2v_cut_count and not self.buzzy_cut_count:
            object.__setattr__(self, "buzzy_cut_count", self.i2v_cut_count)
        elif self.buzzy_cut_count and not self.i2v_cut_count:
            object.__setattr__(self, "i2v_cut_count", self.buzzy_cut_count)
        return self