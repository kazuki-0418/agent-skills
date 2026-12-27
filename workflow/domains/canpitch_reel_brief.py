"""Structured pre-production brief (お題ファイル) for canpitch reel scripts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from integrations.obsidian.common import split_frontmatter

from ..schemas import NonBlank

# NonBlank carries min_length=1; a separate Annotated type so min_length=10 is not overridden.
BriefText = Annotated[str, Field(min_length=10)]

Phase = Literal["exploratory", "confirmatory"]
TargetMetric = Literal["sends_per_reach", "avg_watch_time", "likes_per_reach", "skip_rate_3s", "saves"]

_VALID_METRICS = frozenset(
    {"sends_per_reach", "avg_watch_time", "likes_per_reach", "skip_rate_3s", "saves"}
)


class ProductionAudioSoundscape(BaseModel):
    """Gate 1 soundscape contract: no bare TTS on dead silence."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    ambient_or_diegetic: BriefText = Field(
        description="Room tone and/or diegetic SFX (e.g. 0.5s call-join chime), not vacuum TTS",
    )
    pre_speech_pause: bool = Field(
        default=True,
        description="Intentional breath or pause before the first key spoken line",
    )


class CanpitchReelPreProductionBrief(BaseModel):
    """Production contract for one reel iteration: angle, hypothesis, metric, and guardrails."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    phase: Phase = Field(
        description=(
            "exploratory: new-format exploration without rigid numerical targets; "
            "confirmatory: single-variable comparison from reel #2 onward"
        )
    )
    angle: BriefText = Field(description="Target persona and concrete pain point (angle-first)")
    hypothesis: BriefText = Field(description="The single variable changed and why it should work")
    target_metric: TargetMetric = Field(
        description="Primary Instagram signal this reel is meant to move directionally",
    )
    guardrails: list[NonBlank] = Field(
        min_length=1,
        description="Quality and brand lower bounds (anti-clickbait, policy, tone)",
    )
    format_constraint: BriefText = Field(
        description="Lightweight format rule (e.g. simple text-thought visual skit; no heavy production)",
    )
    primary_source_evidence: BriefText = Field(
        description=(
            "Real primary-source basis for this reel: verbatim SNS quote, lived meeting moment, "
            "or observed metric—not a generic AI-imagined pain point"
        ),
    )
    pre_publish_thresholds: dict[str, Any] | None = Field(
        default=None,
        description="Reserved for マーケ分析部長 before publishing; generator and critic must not invent this",
    )
    visual_rules: BriefText | None = Field(
        default=None,
        description="Locked wardrobe/hair/setting for I2V cuts (character consistency)",
    )
    audio_soundscape: ProductionAudioSoundscape | None = Field(
        default=None,
        description="Ambient/diegetic bed and pauses under dialogue (anti vacuum-TTS)",
    )
    i2v_long_segment_justified_cut_indices: list[int] = Field(
        default_factory=list,
        description="Beat cut_index values allowed to exceed clean I2V trim window (4s+)",
    )

    @field_validator("guardrails")
    @classmethod
    def _guardrails_are_nonempty(cls, value: list[str]) -> list[str]:
        if any(not item.strip() for item in value):
            raise ValueError("guardrails must not contain blank items")
        return value


def _parse_mapping(text: str, *, path: Path) -> dict[str, Any]:
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    elif text.lstrip().startswith("---"):
        try:
            data, _ = split_frontmatter(text)
        except ValueError as exc:
            raise ValueError(f"{path}: {exc}") from exc
        if not data:
            raise ValueError(f"{path}: frontmatter must contain the brief mapping")
    else:
        data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: brief must be a mapping at the top level")
    return data


def load_brief_file(path: str | Path) -> dict[str, Any]:
    """Load and validate a brief from YAML, JSON, or YAML frontmatter in a markdown file."""
    resolved = Path(path)
    data = _parse_mapping(resolved.read_text(encoding="utf-8"), path=resolved)
    return CanpitchReelPreProductionBrief.model_validate(data).model_dump(mode="json")


def metric_choices_for_docs() -> str:
    return ", ".join(sorted(_VALID_METRICS))