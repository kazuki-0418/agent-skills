"""Gate 1: load canonical spec text and validate drafts into a production manifest."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from ..domains.canpitch_reel import CanpitchReelScriptDraft
from .editing_specs import (
    EditSpec,
    RetentionPlan,
    validate_edit_spec_alignment,
    validate_retention_plan,
)
from .manifest import CutI2VSpec, ProductionManifest
from .providers.constants import (
    FAL_I2V_MODEL,
    LEGACY_I2V_MODEL_BUZZY,
    LEGACY_I2V_MODEL_SEEDANCE,
    MediaProvider,
    canonical_media_provider,
    default_media_provider,
)
from .providers.manifest_compat import (
    default_image_model_for_provider,
    default_video_model_for_provider,
    reject_deprecated_provider_for_new_run,
)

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

# I2V must not bake readable text / UI into generated pixels (Remotion overlays only).
_I2V_INFRAME_TEXT_UI = re.compile(
    r"(?:readable|legible|on[-\s]?screen)\s+text|text\s+(?:on|in)\s+(?:screen|frame|video)|"
    r"映像内(?:に)?(?:文字|テキスト|字幕)(?:を|に)?(?:描画|表示|入れ)|画面内(?:に)?(?:文字|ロゴ)(?:を|に)?(?:描画|表示)|"
    r"(?:render|draw|show|display|generate|put|add)\s+(?:the\s+)?(?:readable\s+)?(?:text|caption|subtitle|logo|ui|interface)",
    re.IGNORECASE,
)

_KNOWN_FORMATS = frozenset({"inner_voice_picture_drama", "solo_pov", "two_person_dialogue"})

_DEFAULT_VOICE_ID = "production-default-voice"

_SAFE_ZONE_SAMPLE_SECONDS = ("0.0", "1.0", "3.0")

MAX_I2V_RETRIES_PER_CUT = 3

_CLEAN_TRIM_PREFERRED_MAX_SEC = 2.5
_LONG_I2V_TRIM_WARN_SEC = 4.0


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


def _parse_timing_duration_sec(timing_sec: str) -> float | None:
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(timing_sec))]
    if len(nums) >= 2:
        return max(nums[1] - nums[0], 0.0)
    if len(nums) == 1:
        return nums[0]
    return None


def _check_uniform_mechanical_shot_pacing(beats: Sequence[Mapping[str, Any]]) -> list[str]:
    """Flag 3+ cuts with identical 3–4s duration and zero variance (AI slop pacing)."""
    errors: list[str] = []
    durations: list[float] = []
    for beat in beats:
        dur = _parse_timing_duration_sec(str(beat.get("timing_sec", "")))
        if dur is not None:
            durations.append(dur)
    if len(durations) < 3:
        return errors
    in_band = [d for d in durations if 3.0 <= d <= 4.0]
    if len(in_band) < 3:
        return errors
    if len(set(round(d, 3) for d in in_band)) == 1:
        errors.append(
            "cut-sheet pacing: uniform mechanical shot lengths "
            f"({in_band[0]:.1f}s × {len(in_band)} cuts, zero variance in 3–4s band)"
        )
    return errors


def _check_i2v_trim_windows(
    beats: Sequence[Mapping[str, Any]],
    brief: Mapping[str, Any] | None,
) -> list[str]:
    """Prefer 1.5–2.5s trimmed I2V segments; require justification before 4s+ holds."""
    errors: list[str] = []
    justified = {int(i) for i in (brief or {}).get("i2v_long_segment_justified_cut_indices") or []}
    for index, beat in enumerate(beats):
        dur = _parse_timing_duration_sec(str(beat.get("timing_sec", "")))
        if dur is None:
            continue
        if dur >= _LONG_I2V_TRIM_WARN_SEC and index not in justified:
            errors.append(
                f"beats.{index}.timing_sec: I2V segment {dur:.1f}s exceeds clean trim guidance "
                f"(prefer {_CLEAN_TRIM_PREFERRED_MAX_SEC}s trimmed before distortion); "
                "set i2v_long_segment_justified_cut_indices or shorten the beat"
            )
    return errors


def _check_visual_rules_lock(brief: Mapping[str, Any] | None) -> list[str]:
    visual = str((brief or {}).get("visual_rules") or "").strip()
    if len(visual) < 10:
        return [
            "pre_production_brief.visual_rules: required locked wardrobe/hair/setting for I2V cuts"
        ]
    return []


def _check_i2v_no_inframe_text_ui(
    beats: Sequence[Mapping[str, Any]],
    motion_notes: Sequence[str],
) -> list[str]:
    """Scan only I2V direction (visual + motion), not Remotion overlay captions or spoken dialogue."""
    errors: list[str] = []
    for index, beat in enumerate(beats):
        motion = motion_notes[index] if index < len(motion_notes) else ""
        blob = f"{_acting_text(beat)} {motion}"
        if _I2V_INFRAME_TEXT_UI.search(blob):
            errors.append(
                f"beats.{index}: I2V must not render readable in-frame text/logos/UI "
                "(use deterministic Remotion overlays)"
            )
    return errors


def _check_audio_soundscape(brief: Mapping[str, Any] | None, *, require_join: bool) -> list[str]:
    errors: list[str] = []
    soundscape = (brief or {}).get("audio_soundscape")
    if not isinstance(soundscape, dict):
        return ["pre_production_brief.audio_soundscape: required (anti vacuum-TTS)"]
    ambient = str(soundscape.get("ambient_or_diegetic") or "").strip()
    if len(ambient) < 10:
        errors.append(
            "pre_production_brief.audio_soundscape.ambient_or_diegetic: "
            "require ambient room tone or diegetic SFX"
        )
    if soundscape.get("pre_speech_pause") is not True:
        errors.append(
            "pre_production_brief.audio_soundscape.pre_speech_pause: "
            "require intentional breath/pre-key-line pause"
        )
    if require_join and "chime" not in ambient.casefold() and "join" not in ambient.casefold() and "通話" not in ambient:
        errors.append(
            "pre_production_brief.audio_soundscape: W53+ requires diegetic call-join cue "
            "(e.g. 0.5s video-call chime) in ambient_or_diegetic"
        )
    return errors


def _collapse_for_match(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def _check_anti_repetition_and_primary_source(
    draft: Mapping[str, Any],
    brief: Mapping[str, Any] | None,
    vault_context: Sequence[Mapping[str, str]] | None,
) -> list[str]:
    errors: list[str] = []
    evidence = str((brief or {}).get("primary_source_evidence") or "").strip()
    if len(evidence) < 10:
        errors.append("pre_production_brief.primary_source_evidence: required primary-source grounding")
    fmt = str(draft.get("format_type") or "")
    hook = _collapse_for_match(str(draft.get("hook_line") or ""))
    for note in vault_context or []:
        content = note.get("content") or ""
        path = note.get("path") or ""
        kind = note.get("kind") or ""
        if kind not in ("winners", "wiki", "production_memory_index") and not path.startswith("winners/"):
            continue
        if fmt and fmt in content and hook and hook in _collapse_for_match(content):
            errors.append(
                f"anti-repetition: same format_type={fmt!r} and hook_line as recent vault note {path!r}"
            )
            break
    return errors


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


def _build_i2v_prompt(
    beat: Mapping[str, Any],
    *,
    cut_index: int,
    provider: str | MediaProvider,
) -> tuple[str, str]:
    visual = str(beat.get("visual_emotion_reason", "")).strip()
    spoken = str(beat.get("spoken_line", "")).strip()
    motion = (
        f"Acting clip cut {cut_index}: emotion-led gaze, head tilt, and shoulder movement. "
        f"Lip-sync subtle; do not flatten expression. Scene intent: {visual}"
    )
    provider_value = canonical_media_provider(provider)
    if provider_value == MediaProvider.SEEDANCE.value:
        lead = f"Seedance {LEGACY_I2V_MODEL_SEEDANCE} I2V, 9:16, subtle continuous motion from reference still. "
    elif provider_value == MediaProvider.BUZZY.value:
        lead = f"Buzzy AI {LEGACY_I2V_MODEL_BUZZY} I2V, 9:16, subtle continuous motion from reference still. "
    else:
        lead = (
            f"fal.ai {FAL_I2V_MODEL} I2V, 9:16, 720p, subtle continuous motion from reference still. "
        )
    prompt = (
        f"{lead}"
        "No readable in-frame text, logos, or UI screens. "
        f"{motion} Dialogue energy: {spoken[:120]}"
    )
    return prompt, motion


def validate_and_build_manifest(
    draft: Mapping[str, Any],
    *,
    pre_production_brief: Mapping[str, Any] | None = None,
    spec_profile: Literal["w53_plus", "legacy"] = "w53_plus",
    spec_path: Path | None = None,
    vault_context: Sequence[Mapping[str, str]] | None = None,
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

    beats = list(draft.get("beats") or [])
    if spec_profile == "w53_plus":
        errors.extend(_check_uniform_mechanical_shot_pacing(beats))
        errors.extend(_check_i2v_trim_windows(beats, pre_production_brief))
        errors.extend(_check_visual_rules_lock(pre_production_brief))
        errors.extend(_check_audio_soundscape(pre_production_brief, require_join=True))
        errors.extend(_check_anti_repetition_and_primary_source(draft, pre_production_brief, vault_context))

    retention_plan: RetentionPlan | None = None
    if draft.get("retention_plan") is not None:
        try:
            retention_plan = RetentionPlan.model_validate(draft["retention_plan"])
        except Exception as exc:
            errors.append(f"retention_plan schema invalid: {exc}")
            return None, errors
        errors.extend(validate_retention_plan(retention_plan))

    edit_spec: EditSpec | None = None
    if draft.get("edit_spec") is not None:
        try:
            edit_spec = EditSpec.model_validate(draft["edit_spec"])
        except Exception as exc:
            errors.append(f"edit_spec schema invalid: {exc}")
            return None, errors

    script_payload = dict(draft)
    script_payload.pop("retention_plan", None)
    script_payload.pop("edit_spec", None)

    try:
        script = CanpitchReelScriptDraft.model_validate(script_payload)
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
    motion_notes_list: list[str] = []
    for index, beat in enumerate(script.beats):
        prompt, motion = _build_i2v_prompt(beat.model_dump(), cut_index=index, provider=provider)
        motion_notes_list.append(motion)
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

    slop_inframe = _check_i2v_no_inframe_text_ui(
        [b.model_dump() for b in script.beats],
        motion_notes_list,
    )
    if slop_inframe:
        return None, slop_inframe

    if needs_proto and not cuts:
        errors.append("requires_one_cut_prototype but no beats")
        return None, errors

    errors.extend(
        validate_edit_spec_alignment(
            edit_spec, cut_indexes=[c.cut_index for c in cuts]
        )
    )
    if errors:
        return None, errors

    provider_value = canonical_media_provider(provider)
    visual_rules = str((pre_production_brief or {}).get("visual_rules") or "").strip() or None
    soundscape_raw = (pre_production_brief or {}).get("audio_soundscape")
    audio_soundscape = soundscape_raw if isinstance(soundscape_raw, dict) else None

    manifest = ProductionManifest(
        provider=provider_value,
        image_model=default_image_model_for_provider(provider_value),
        video_model=default_video_model_for_provider(provider_value),
        format_type=script.format_type,
        single_voice_id=_DEFAULT_VOICE_ID,
        require_video_call_join_sfx=require_join,
        requires_one_cut_prototype=needs_proto,
        prototype_cut_index=prototype_index,
        visual_rules=visual_rules,
        max_i2v_retries_per_cut=MAX_I2V_RETRIES_PER_CUT,
        audio_soundscape=audio_soundscape,
        retention_plan=retention_plan,
        edit_spec=edit_spec,
        made_with_ai_required=spec_profile == "w53_plus",
        cuts=cuts,
        expected_spoken_lines=spoken_lines,
    )
    return manifest, []


def safe_zone_sample_seconds() -> tuple[str, ...]:
    return _SAFE_ZONE_SAMPLE_SECONDS