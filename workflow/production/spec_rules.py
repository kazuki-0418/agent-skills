"""Gate 1: load canonical spec text and validate drafts into a production manifest."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from ..domains.canpitch_reel import CanpitchReelScriptDraft
from .manifest import CutI2VSpec, ProductionManifest
from .providers.constants import (
    FAL_I2V_MODEL,
    FAL_IMAGE_MODEL_EDIT,
    MediaProvider,
    default_media_provider,
)
from .providers.manifest_compat import reject_deprecated_provider_for_new_run

_DEFAULT_SPEC = Path(__file__).resolve().parent.parent / "specs" / "05-reel-production-specs.md"

_SPEC_ANCHORS: tuple[str, ...] = (
    "静止画の切り替え",
    "fal.ai",
    "1 カットだけ試作",
    "0.5 秒地点にビデオ通話",
    "1080×1920",
)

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

_PICTURE_DRAMA_HINT = re.compile(r"絵の劇|picture[_\s-]?drama|inner_voice", re.IGNORECASE)

_LIGHTWEIGHT_ONLY = re.compile(
    r"軽量(?:ビジュアル|演出|アニメーション)のみ|lightweight.*only|静止.*文字のみ|文字だけ",
    re.IGNORECASE,
)

# Source copy must declare character acting / I2V intent (auto-generated prompts do not count).
_AFFIRMATIVE_I2V_ACTING = re.compile(
    r"I2V|画像からの動画|Buzzy|fal\.ai|Kling|演技|視線|肩|首|動き|表情|acting|motion|continuous motion|見せる|"
    r"頭の動き|視線の動き|肩の動き",
    re.IGNORECASE,
)

_KNOWN_FORMATS = frozenset({"inner_voice_picture_drama", "solo_pov", "two_person_dialogue"})

_DEFAULT_VOICE_ID = "production-default-voice"

_SAFE_ZONE_SAMPLE_SECONDS = ("0.0", "1.0", "3.0")


def default_spec_path() -> Path:
    return _DEFAULT_SPEC


def load_spec_text(spec_path: Path | None = None) -> str:
    path = spec_path or _DEFAULT_SPEC
    text = path.read_text(encoding="utf-8")
    missing = [anchor for anchor in _SPEC_ANCHORS if anchor not in text]
    if missing:
        raise ValueError(
            f"production spec {path} is missing canonical anchors: {', '.join(missing)}"
        )
    return text


def _visual_text(beat: Mapping[str, Any]) -> str:
    """Visual direction for slideshow checks (includes on-screen text)."""
    parts = [str(beat.get("visual_emotion_reason", "")), str(beat.get("on_screen_text", ""))]
    return " ".join(parts)


def _acting_text(beat: Mapping[str, Any]) -> str:
    """Source copy for I2V acting intent — excludes hook caption text."""
    return str(beat.get("visual_emotion_reason", ""))


def _source_declares_i2v_acting(text: str) -> bool:
    return bool(_AFFIRMATIVE_I2V_ACTING.search(text))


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


def _missing_affirmative_i2v_direction(draft: Mapping[str, Any], brief: Mapping[str, Any] | None) -> list[str]:
    """Reject picture-drama / lightweight framing without explicit character-motion / I2V acting in source copy."""
    errors: list[str] = []
    fmt = str(draft.get("format_type", ""))
    constraint = str((brief or {}).get("format_constraint", ""))
    picture_drama = fmt == "inner_voice_picture_drama" or bool(_PICTURE_DRAMA_HINT.search(constraint))

    for index, beat in enumerate(draft.get("beats") or []):
        visual = _acting_text(beat)
        if _LIGHTWEIGHT_ONLY.search(visual):
            errors.append(f"beats.{index}.visual_emotion_reason: still-only/lightweight direction without I2V acting")
            continue
        if not _source_declares_i2v_acting(visual):
            errors.append(
                f"beats.{index}.visual_emotion_reason: missing explicit character-motion / I2V acting "
                "(required fal.ai Kling I2V acting clip per spec §3)"
            )

    if picture_drama and not _source_declares_i2v_acting(constraint):
        if not any(_source_declares_i2v_acting(_acting_text(b)) for b in draft.get("beats") or []):
            errors.append(
                "pre_production_brief.format_constraint: picture-drama framing without explicit I2V acting "
                "requirements in brief or beats"
            )
    return errors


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
        f"fal.ai {FAL_I2V_MODEL} I2V, 9:16, 720p, subtle continuous motion from reference still. "
        f"{motion} Dialogue energy: {spoken[:120]}"
    )
    return prompt, motion


def validate_and_build_manifest(
    draft: Mapping[str, Any],
    *,
    pre_production_brief: Mapping[str, Any] | None = None,
    spec_profile: Literal["w53_plus", "legacy"] = "w53_plus",
    spec_path: Path | None = None,
    media_provider: MediaProvider | str | None = None,
    allow_legacy_media_provider: bool = False,
) -> tuple[ProductionManifest | None, list[str]]:
    """Return (manifest, errors). On errors, manifest is None."""
    errors: list[str] = []
    provider = media_provider or default_media_provider()
    legacy_err = reject_deprecated_provider_for_new_run(
        provider, allow_legacy_media_provider=allow_legacy_media_provider
    )
    if legacy_err:
        errors.append(legacy_err)
        return None, errors

    try:
        load_spec_text(spec_path)
    except (OSError, ValueError) as exc:
        errors.append(f"production spec invalid: {exc}")
        return None, errors

    enriched = dict(draft)
    if pre_production_brief:
        enriched["_brief_format_constraint"] = pre_production_brief.get("format_constraint", "")

    errors.extend(_mentions_static_slideshow(enriched))
    errors.extend(_missing_affirmative_i2v_direction(enriched, pre_production_brief))

    try:
        script = CanpitchReelScriptDraft.model_validate(draft)
    except Exception as exc:  # pydantic ValidationError
        errors.append(f"draft fails CanpitchReelScriptDraft schema: {exc}")
        return None, errors

    if errors:
        return None, errors

    require_join = spec_profile == "w53_plus"
    needs_proto = _needs_prototype(draft, pre_production_brief)
    prototype_index = 0

    cuts: list[CutI2VSpec] = []
    spoken_lines: list[str] = [script.hook_line]
    for index, beat in enumerate(script.beats):
        prompt, motion = _build_i2v_prompt(beat.model_dump(), cut_index=index)
        cuts.append(
            CutI2VSpec(
                cut_index=index,
                timing_sec=beat.timing_sec,
                spoken_line=beat.spoken_line,
                on_screen_text=beat.on_screen_text,
                i2v_prompt=prompt,
                motion_notes=motion,
                reference_image_required=True,
                is_prototype_cut=index == prototype_index,
            )
        )
        spoken_lines.append(beat.spoken_line)
    spoken_lines.append(script.closing_line)

    if needs_proto and not cuts:
        errors.append("requires_one_cut_prototype but no beats")
        return None, errors

    provider_value = provider.value if isinstance(provider, MediaProvider) else str(provider)
    manifest = ProductionManifest(
        provider=provider_value,
        image_model=FAL_IMAGE_MODEL_EDIT,
        video_model=FAL_I2V_MODEL,
        format_type=script.format_type,
        single_voice_id=_DEFAULT_VOICE_ID,
        require_video_call_join_sfx=require_join,
        requires_one_cut_prototype=needs_proto,
        prototype_cut_index=prototype_index,
        cuts=cuts,
        expected_spoken_lines=spoken_lines,
    )
    return manifest, []


def safe_zone_sample_seconds() -> tuple[str, ...]:
    return _SAFE_ZONE_SAMPLE_SECONDS