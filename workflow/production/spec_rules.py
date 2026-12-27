"""Gate 1: load canonical spec text and validate drafts into a production manifest."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from ..domains.canpitch_reel import CanpitchReelScriptDraft
from .manifest import CutI2VSpec, ProductionManifest

_DEFAULT_SPEC = Path(__file__).resolve().parent.parent / "specs" / "05-reel-production-specs.md"

# Static-image / slideshow-only directions (hard reject per spec §3).
_STATIC_SLIDESHOW_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"静止画(?:のみ|だけ|切り替え)",
        r"スライドショー",
        r"\bslideshow\b",
        r"static[-\s]?image",
        r"zoompan|ケン・?バーンズ|ken\s*burns",
        r"2\s*値.*口",
        r"口パクのみ",
        r"2値の口パク",
        r"画面全体のズームだけ",
    )
)

_KNOWN_FORMATS = frozenset({"inner_voice_picture_drama", "solo_pov", "two_person_dialogue"})

_DEFAULT_VOICE_ID = "production-default-voice"


def default_spec_path() -> Path:
    return _DEFAULT_SPEC


def load_spec_text(spec_path: Path | None = None) -> str:
    path = spec_path or _DEFAULT_SPEC
    return path.read_text(encoding="utf-8")


def _visual_text(beat: Mapping[str, Any]) -> str:
    parts = [str(beat.get("visual_emotion_reason", "")), str(beat.get("on_screen_text", ""))]
    return " ".join(parts)


def _mentions_static_slideshow(draft: Mapping[str, Any]) -> list[str]:
    hits: list[str] = []
    for index, beat in enumerate(draft.get("beats") or []):
        blob = _visual_text(beat)
        for pattern in _STATIC_SLIDESHOW_PATTERNS:
            if pattern.search(blob):
                hits.append(f"beats.{index}: matches static-slideshow pattern {pattern.pattern!r}")
    fmt = str(draft.get("format_type", ""))
    if re.search(r"静止画|slideshow", fmt, re.IGNORECASE):
        hits.append("format_type implies static slideshow")
    brief = draft.get("_brief_format_constraint") or ""
    for pattern in _STATIC_SLIDESHOW_PATTERNS:
        if pattern.search(str(brief)):
            hits.append("pre_production_brief.format_constraint matches static-slideshow pattern")
    return hits


def _needs_prototype(draft: Mapping[str, Any], brief: Mapping[str, Any] | None) -> bool:
    fmt = str(draft.get("format_type", ""))
    if fmt not in _KNOWN_FORMATS:
        return True
    if brief and brief.get("phase") == "exploratory":
        return True
    constraint = str((brief or {}).get("format_constraint", ""))
    if re.search(r"新しい|新型|試作|未検証|new format", constraint, re.IGNORECASE):
        return True
    return False


def _build_i2v_prompt(beat: Mapping[str, Any], *, cut_index: int) -> tuple[str, str]:
    visual = str(beat.get("visual_emotion_reason", "")).strip()
    spoken = str(beat.get("spoken_line", "")).strip()
    motion = (
        f"Acting clip cut {cut_index}: emotion-led gaze, head tilt, and shoulder movement. "
        f"Lip-sync subtle; do not flatten expression. Scene intent: {visual}"
    )
    prompt = (
        "Buzzy AI I2V, 9:16, subtle continuous motion from reference still. "
        f"{motion} Dialogue energy: {spoken[:120]}"
    )
    return prompt, motion


def validate_and_build_manifest(
    draft: Mapping[str, Any],
    *,
    pre_production_brief: Mapping[str, Any] | None = None,
    spec_profile: Literal["w53_plus", "legacy"] = "w53_plus",
    spec_path: Path | None = None,
) -> tuple[ProductionManifest | None, list[str]]:
    """Return (manifest, errors). On errors, manifest is None."""
    errors: list[str] = []
    _ = load_spec_text(spec_path)  # ensure canonical spec is present on disk

    enriched = dict(draft)
    if pre_production_brief:
        enriched["_brief_format_constraint"] = pre_production_brief.get("format_constraint", "")

    errors.extend(_mentions_static_slideshow(enriched))

    try:
        script = CanpitchReelScriptDraft.model_validate(draft)
    except Exception as exc:  # pydantic ValidationError
        errors.append(f"draft fails CanpitchReelScriptDraft schema: {exc}")
        return None, errors

    require_join = spec_profile == "w53_plus"
    needs_proto = _needs_prototype(draft, pre_production_brief)
    prototype_index = 0

    cuts: list[CutI2VSpec] = []
    spoken_lines: list[str] = [script.hook_line]
    for index, beat in enumerate(script.beats):
        prompt, motion = _build_i2v_prompt(beat.model_dump(), cut_index=index)
        if not prompt.strip() or "subtle continuous motion" not in prompt:
            errors.append(f"beats.{index}: missing I2V motion spec")
        cuts.append(
            CutI2VSpec(
                cut_index=index,
                timing_sec=beat.timing_sec,
                spoken_line=beat.spoken_line,
                on_screen_text=beat.on_screen_text,
                buzzy_i2v_prompt=prompt,
                motion_notes=motion,
                reference_image_required=True,
                is_prototype_cut=index == prototype_index,
            )
        )
        spoken_lines.append(beat.spoken_line)
    spoken_lines.append(script.closing_line)

    if needs_proto and not cuts:
        errors.append("requires_one_cut_prototype but no beats")

    if errors:
        return None, errors

    manifest = ProductionManifest(
        format_type=script.format_type,
        single_voice_id=_DEFAULT_VOICE_ID,
        require_video_call_join_sfx=require_join,
        requires_one_cut_prototype=needs_proto,
        prototype_cut_index=prototype_index,
        cuts=cuts,
        expected_spoken_lines=spoken_lines,
    )
    return manifest, []