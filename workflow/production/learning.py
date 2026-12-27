"""Production learning loop: tags, metrics join, offline consolidation."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from .cli_support import keyframe_reference_hash
from .learning_schemas import (
    PostPublishMetrics,
    ProductionTagsRecord,
    VisualBreakdown6Items,
    normalize_skip_rate,
)
from .state import ProductionState

HookHoldDiagnosis = Literal["low_hook", "high_hook_low_hold", "winner", "inconclusive"]

VIEWS_INCONCLUSIVE_THRESHOLD = 100
SKIP_WINNER_MAX = 0.605
SKIP_LOW_HOOK_MIN = 0.70
HOLD_RATIO_WEAK = 0.40

from .providers.constants import default_media_provider
from .providers.manifest_compat import coerce_production_manifest
_DEFAULT_VOICE_SPEED = 1.0

PROTECTED_PLAYBOOKS_DIR = "playbooks"
PROTECTED_SPEC_FILENAME = "05-reel-production-specs.md"

COMPETITOR_WINNING_PLAYBOOK = "playbooks/canpitch-winning-structures.md"
COMPETITOR_BREAKDOWN_GLOB = "canpitch-reel-primary-breakdowns-*.md"

_VISUAL_BREAKDOWN_HEADING = re.compile(
    r"^##\s+Visual breakdown.*$",
    re.IGNORECASE | re.MULTILINE,
)
_LEGACY_BREAKDOWN_KEYS = {
    "pacing": re.compile(r"カット尺|pacing", re.IGNORECASE),
    "framing_z_axis": re.compile(r"Z\s*軸|framing", re.IGNORECASE),
    "eyeline_reaction": re.compile(r"視線|eyeline", re.IGNORECASE),
    "vertical_stack": re.compile(r"縦配置|vertical", re.IGNORECASE),
    "audio_silence": re.compile(r"音と間|audio", re.IGNORECASE),
    "emotional_peak": re.compile(r"心が動いた|emotional", re.IGNORECASE),
}


def _path_inside_vault(vault_root: Path, path: Path) -> bool:
    try:
        return path.resolve().is_relative_to(vault_root.resolve())
    except (OSError, ValueError, RuntimeError):
        # RuntimeError: cyclic symlink on resolve() (Python 3.11+)
        return False


def parse_visual_breakdown_from_note(text: str) -> dict[str, Any] | None:
    """Parse 6-item breakdown from a winner or competitor note; returns None if absent."""
    block: str | None = None
    match = _VISUAL_BREAKDOWN_HEADING.search(text)
    if match:
        block = text[match.end() :].split("\n## ", 1)[0]
    payload: dict[str, str] = {}
    if block:
        for line in block.splitlines():
            stripped = line.strip()
            if not stripped.startswith("- "):
                continue
            if ":" not in stripped:
                continue
            key_part, _, value = stripped[2:].partition(":")
            key = key_part.strip()
            val = value.strip()
            if key and val:
                payload[key] = val
    alias_map = {
        "pacing": "pacing",
        "カット尺のリズム": "pacing",
        "framing_z_axis": "framing_z_axis",
        "ショットサイズと Z 軸": "framing_z_axis",
        "eyeline_reaction": "eyeline_reaction",
        "視線とリアクション": "eyeline_reaction",
        "vertical_stack": "vertical_stack",
        "縦配置": "vertical_stack",
        "audio_silence": "audio_silence",
        "音と間の設計": "audio_silence",
        "emotional_peak": "emotional_peak",
        "視聴者の心が動いた瞬間": "emotional_peak",
    }
    normalized: dict[str, str] = {}
    for raw_key, val in payload.items():
        field = alias_map.get(raw_key) or alias_map.get(raw_key.split("(")[0].strip())
        if field:
            normalized[field] = val
    if len(normalized) < 6:
        for field, pattern in _LEGACY_BREAKDOWN_KEYS.items():
            if field in normalized:
                continue
            for line in text.splitlines():
                if pattern.search(line) and ":" in line:
                    normalized[field] = line.split(":", 1)[1].strip()
                    break
    try:
        return VisualBreakdown6Items.model_validate(normalized).model_dump()
    except ValidationError:
        return None


def _extract_competitor_sections(text: str) -> str:
    """Keep winning / failure / emotional trigger sections for Gate 1 context."""
    markers = (
        "成功事例",
        "失敗パターン",
        "視聴者の心が動いた瞬間",
    )
    chunks: list[str] = []
    for marker in markers:
        pattern = re.compile(rf"#{1,3}\s*[^\n]*{re.escape(marker)}[^\n]*\n", re.IGNORECASE)
        for hit in pattern.finditer(text):
            start = hit.end()
            rest = text[start:]
            end = re.search(r"\n#{1,3}\s", rest)
            body = rest[: end.start()] if end else rest
            chunks.append(f"### {marker}\n{body.strip()}\n")
    return "\n".join(chunks).strip()


def load_competitor_research_context(
    vault_root: Path,
    *,
    max_chars: int,
) -> list[dict[str, str]]:
    """Bounded competitor visual research for Gate 1 (playbook + latest primary breakdown)."""
    if max_chars < 1:
        return []
    vault_root = vault_root.expanduser().resolve()
    notes: list[dict[str, str]] = []
    remaining = max_chars

    def _append(path: Path, kind: str) -> None:
        nonlocal remaining
        if remaining <= 0:
            return
        if not _path_inside_vault(vault_root, path):
            return
        text = _safe_read_utf8(path)
        if text is None:
            return
        excerpt = _extract_competitor_sections(text) or text
        if len(excerpt) > remaining:
            excerpt = excerpt[: max(0, remaining - 12)] + "\n…[trimmed]"
        rel = path.relative_to(vault_root).as_posix()
        notes.append({"path": rel, "kind": kind, "content": excerpt})
        remaining = max(0, remaining - len(excerpt))

    playbook = vault_root / COMPETITOR_WINNING_PLAYBOOK
    if playbook.is_file():
        _append(playbook, "competitor_playbook")

    research_dir = vault_root / "04-research"
    if research_dir.is_dir():
        candidates: list[tuple[float, Path]] = []
        for path in research_dir.glob(COMPETITOR_BREAKDOWN_GLOB):
            if not _path_inside_vault(vault_root, path):
                continue
            try:
                candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
        candidates.sort(key=lambda item: item[0], reverse=True)
        if candidates:
            _append(candidates[0][1], "competitor_breakdown")

    return notes


def _safe_read_utf8(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _load_production_tags_file(path: Path) -> dict[str, Any] | None:
    text = _safe_read_utf8(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _iso_week_id(draft: Mapping[str, Any], brief: Mapping[str, Any] | None) -> str:
    if brief and brief.get("week_id"):
        return str(brief["week_id"])
    created = str(draft.get("created") or "")[:10]
    if created:
        try:
            dt = datetime.fromisoformat(created)
            return f"{dt.isocalendar().year}-W{dt.isocalendar().week:02d}"
        except ValueError:
            pass
    return "unknown-week"


def _hook_archetype(draft: Mapping[str, Any]) -> str:
    return str(draft.get("format_type") or "unknown")


def _has_on_screen_hook_text(draft: Mapping[str, Any]) -> bool:
    hook = str(draft.get("hook_line") or "").strip()
    beats = draft.get("beats") or []
    if not beats:
        return False
    first = beats[0]
    if not isinstance(first, Mapping):
        return False
    ost = str(first.get("on_screen_text") or "").strip()
    return bool(ost and ost != hook)


def _ending_cta_type(draft: Mapping[str, Any]) -> str:
    closing = str(draft.get("closing_line") or "")
    caption = str(draft.get("caption_and_app_note") or "")
    blob = f"{closing} {caption}".lower()
    if "保存" in blob or "save" in blob:
        return "save"
    if "canpitch" in blob or "アプリ" in blob:
        return "app_note"
    if "試" in closing or "try" in blob:
        return "try_phrase"
    return "other"


def _duration_from_state(state: ProductionState) -> float | None:
    artifact = Path(state["artifact_dir"])
    rel = state.get("rendered_mp4_path")
    if rel:
        meta_path = (artifact / rel).with_suffix(".meta.json")
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and meta.get("duration_sec") is not None:
                    return float(meta["duration_sec"])
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                pass
    manifest = state.get("production_manifest") or {}
    cuts = manifest.get("cuts") or []
    if not cuts:
        return None
    total = 0.0
    for cut in cuts:
        timing = str(cut.get("timing_sec") or "")
        nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", timing)]
        if len(nums) >= 2:
            total += max(nums[1] - nums[0], 0.0)
        elif len(nums) == 1:
            total += nums[0]
    return total or None


def derive_visual_breakdown_from_production(state: ProductionState) -> dict[str, Any]:
    """Summarize approved brief/draft/manifest into the 6-item vertical directing schema."""
    draft = state.get("draft") or {}
    brief = state.get("pre_production_brief") or {}
    manifest = state.get("production_manifest") or {}
    beats = [b for b in (draft.get("beats") or []) if isinstance(b, Mapping)]
    timings = [str(b.get("timing_sec") or "") for b in beats]
    cut_count = len(manifest.get("cuts") or [])
    pacing = (
        f"Beat timings {' → '.join(timings)} ({cut_count} I2V cuts)"
        if timings
        else f"{cut_count} I2V cuts"
    )
    visual_rules = str(brief.get("visual_rules") or manifest.get("visual_rules") or "").strip()
    framing_z_axis = (
        f"9:16 vertical; locked continuity: {visual_rules[:180]}"
        if visual_rules
        else f"9:16 vertical I2V; format={manifest.get('format_type') or draft.get('format_type')}"
    )
    eyeline_bits = [str(b.get("visual_emotion_reason", ""))[:100] for b in beats if str(b.get("visual_emotion_reason", "")).strip()]
    eyeline_reaction = eyeline_bits[0] if eyeline_bits else "Gaze and shoulder-led acting beats"
    ost_samples = [str(b.get("on_screen_text", ""))[:60] for b in beats[:2] if str(b.get("on_screen_text", "")).strip()]
    vertical_stack = (
        "9:16 stack: eyes/face upper, subject mid, Remotion captions lower safe zone; "
        f"overlays: {' | '.join(ost_samples)}"
        if ost_samples
        else "9:16 stack: eyes/face upper, subject mid, Remotion captions lower safe zone"
    )
    soundscape = brief.get("audio_soundscape")
    if isinstance(soundscape, Mapping):
        ambient = str(soundscape.get("ambient_or_diegetic") or "").strip()
        pause = soundscape.get("pre_speech_pause")
        audio_silence = f"{ambient}; pre_speech_pause={pause}"
    else:
        raw_audio = manifest.get("audio_soundscape")
        audio_silence = (
            json.dumps(raw_audio, ensure_ascii=False)
            if isinstance(raw_audio, dict)
            else str(raw_audio or "Ambient/diegetic bed and intentional pauses under dialogue")
        )
    evidence = str(brief.get("primary_source_evidence") or draft.get("hook_line") or "").strip()
    emotional_peak = f"Primary-source peak: {evidence[:200]}"
    return VisualBreakdown6Items.model_validate(
        {
            "pacing": pacing,
            "framing_z_axis": framing_z_axis,
            "eyeline_reaction": eyeline_reaction,
            "vertical_stack": vertical_stack,
            "audio_silence": audio_silence,
            "emotional_peak": emotional_peak,
        }
    ).model_dump()


def build_production_tags(
    state: ProductionState,
    *,
    thread_id: str | None = None,
    winner_log: str | None = None,
) -> dict[str, Any]:
    draft = state.get("draft") or {}
    brief = state.get("pre_production_brief")
    manifest_raw = state.get("production_manifest") or {}
    manifest = (
        coerce_production_manifest(manifest_raw)
        if manifest_raw
        else {}
    )
    duration = _duration_from_state(state)
    raw = {
        "run_id": state.get("run_id"),
        "thread_id": thread_id or state.get("thread_id"),
        "week_id": _iso_week_id(draft, brief),
        "format_type": manifest.get("format_type") or draft.get("format_type"),
        "hook_archetype": _hook_archetype(draft),
        "has_on_screen_hook_text": _has_on_screen_hook_text(draft),
        "duration_sec": duration,
        "provider": manifest.get("provider"),
        "image_model": manifest.get("image_model"),
        "video_model": manifest.get("video_model"),
        "i2v_cut_count": len(manifest.get("cuts") or []),
        "buzzy_cut_count": len(manifest.get("cuts") or []),
        "ending_cta_type": _ending_cta_type(draft),
        "winner_log": winner_log or state.get("winner_log"),
        "outcome": state.get("outcome"),
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "visual_breakdown": state.get("visual_breakdown"),
    }
    return validate_production_tags(raw)


def validate_production_tags(tags: Mapping[str, Any]) -> dict[str, Any]:
    try:
        return ProductionTagsRecord.model_validate(tags).model_dump()
    except ValidationError as exc:
        raise ValueError(f"invalid production_tags: {exc}") from exc


def parse_post_publish_metrics(raw: Mapping[str, Any]) -> PostPublishMetrics:
    try:
        return PostPublishMetrics.model_validate(raw)
    except ValidationError as exc:
        raise ValueError(f"invalid metrics fields: {exc}") from exc


def production_tags_markdown(tags: Mapping[str, Any]) -> str:
    lines = ["## Production tags", ""]
    for key, value in tags.items():
        lines.append(f"- {key}: {value}")
    return "\n".join(lines) + "\n"


def persist_production_tags(
    tags: Mapping[str, Any],
    *,
    vault_root: Path | None,
    artifact_dir: Path | None,
) -> tuple[Path, Path]:
    """Write JSON + markdown sidecar; returns (json_path, md_path)."""
    run_id = str(tags.get("run_id") or "unknown-run")
    stem = re.sub(r"[^\w\-]+", "-", run_id).strip("-") or "run"
    payload_json = json.dumps(tags, ensure_ascii=False, indent=2) + "\n"
    payload_md = "---\n" + json.dumps({"kind": "production_tags", **dict(tags)}, ensure_ascii=False) + "\n---\n\n"
    payload_md += production_tags_markdown(tags)

    if vault_root is not None:
        folder = vault_root / "state" / "production-tags"
        folder.mkdir(parents=True, exist_ok=True)
        json_path = folder / f"{stem}.json"
        md_path = folder / f"{stem}.md"
    elif artifact_dir is not None:
        folder = artifact_dir / "production-tags"
        folder.mkdir(parents=True, exist_ok=True)
        json_path = folder / f"{stem}.json"
        md_path = folder / f"{stem}.md"
    else:
        raise ValueError("vault_root or artifact_dir required")

    json_path.write_text(payload_json, encoding="utf-8")
    md_path.write_text(payload_md, encoding="utf-8")
    return json_path, md_path


def _remotion_meta(state: ProductionState) -> dict[str, Any]:
    artifact = Path(state["artifact_dir"])
    rel = state.get("rendered_mp4_path")
    if not rel:
        return {}
    meta_path = (artifact / rel).with_suffix(".meta.json")
    if meta_path.is_file():
        try:
            parsed = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def compose_winning_recipe(
    state: ProductionState,
    *,
    gate: Literal[2, 4],
    thread_id: str | None,
) -> tuple[str, dict[str, Any], str]:
    draft = state.get("draft") or {}
    manifest_raw = state.get("production_manifest") or {}
    manifest = coerce_production_manifest(manifest_raw) if manifest_raw else {}
    topic = str(state.get("topic") or draft.get("title") or "canpitch reel production")
    root = Path(state["artifact_dir"])
    keyframes = list(state.get("keyframe_paths") or [])
    cuts = manifest.get("cuts") or []
    cut_specs: list[dict[str, Any]] = []
    for cut in cuts:
        idx = int(cut.get("cut_index", 0))
        ref_hash = keyframe_reference_hash(root, keyframes, idx)
        cut_specs.append(
            {
                "cut_index": idx,
                "timing_sec": cut.get("timing_sec"),
                "i2v_prompt": cut.get("i2v_prompt") or cut.get("buzzy_i2v_prompt"),
                "buzzy_i2v_prompt": cut.get("buzzy_i2v_prompt") or cut.get("i2v_prompt"),
                "model": manifest.get("video_model"),
                "reference_hash": ref_hash,
                "motion_notes": cut.get("motion_notes"),
            }
        )
    remotion = _remotion_meta(state)
    hook = str(draft.get("hook_line") or "")
    title = f"production winner gate{gate} {topic}"
    meta: dict[str, Any] = {
        "topic": topic,
        "pipeline": "canpitch_reel_production",
        "gate": gate,
        "run_id": state.get("run_id"),
        "thread_id": thread_id or state.get("thread_id"),
        "format_type": manifest.get("format_type"),
    }
    body_lines = [
        f"# Winning recipe (Gate {gate} approved)",
        "",
        f"- format_type: {manifest.get('format_type')}",
        f"- hook_line: {hook}",
        f"- single_voice_id: {manifest.get('single_voice_id')}",
        f"- voice_speed: {_DEFAULT_VOICE_SPEED}",
        f"- provider: {manifest.get('provider')}",
        f"- image_model: {manifest.get('image_model')}",
        f"- video_model: {manifest.get('video_model')}",
        f"- join_sfx_peak_db: {remotion.get('join_chime_peak_db')}",
        f"- require_video_call_join_sfx: {manifest.get('require_video_call_join_sfx')}",
        f"- remotion safe_zone_1080x1920: {manifest.get('safe_zone_1080x1920', True)}",
        f"- run_id: {state.get('run_id')}",
        f"- thread_id: {thread_id or state.get('thread_id')}",
        "",
        "## Per-cut I2V",
        "",
    ]
    for spec in cut_specs:
        body_lines.append(f"### Cut {spec['cut_index']}")
        body_lines.append(f"- reference_hash: `{spec['reference_hash']}`")
        body_lines.append(f"- prompt: {spec.get('i2v_prompt') or spec.get('buzzy_i2v_prompt')}")
        body_lines.append(f"- motion_notes: {spec['motion_notes']}")
        body_lines.append("")
    body_lines.append("## Remotion caption / safe-zone metadata")
    body_lines.append("```json")
    body_lines.append(json.dumps(remotion or {"safe_zone": "1080x1920"}, ensure_ascii=False, indent=2))
    body_lines.append("```")
    breakdown = state.get("visual_breakdown")
    if breakdown:
        body_lines.extend(["", "## Visual breakdown (6 items)", ""])
        for key in VisualBreakdown6Items.model_fields:
            if breakdown.get(key):
                body_lines.append(f"- {key}: {breakdown[key]}")
        body_lines.append("")
    return title, meta, "\n".join(body_lines)


def diagnose_hook_vs_hold(
    tags: Mapping[str, Any],
    metrics: Mapping[str, Any] | PostPublishMetrics,
) -> HookHoldDiagnosis:
    if isinstance(metrics, PostPublishMetrics):
        views = metrics.views
        skip_f = metrics.skip_rate_fraction()
        avg_watch = metrics.avg_watch_sec
        duration = metrics.duration_sec or tags.get("duration_sec")
    else:
        try:
            parsed = parse_post_publish_metrics(metrics)
        except ValueError:
            return "inconclusive"
        views = parsed.views
        skip_f = parsed.skip_rate_fraction()
        avg_watch = parsed.avg_watch_sec
        duration = parsed.duration_sec or tags.get("duration_sec")
    if views < VIEWS_INCONCLUSIVE_THRESHOLD:
        return "inconclusive"
    if skip_f <= SKIP_WINNER_MAX and views >= VIEWS_INCONCLUSIVE_THRESHOLD:
        return "winner"
    if skip_f >= SKIP_LOW_HOOK_MIN:
        return "low_hook"
    if duration and avg_watch is not None:
        try:
            ratio = float(avg_watch) / float(duration)
        except (TypeError, ValueError, ZeroDivisionError):
            ratio = None
        if ratio is not None and ratio < HOLD_RATIO_WEAK:
            return "high_hook_low_hold"
    return "inconclusive"


def learning_ledger_snippet(
    *,
    tags: Mapping[str, Any],
    metrics: Mapping[str, Any],
    diagnosis: HookHoldDiagnosis,
) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return "\n".join(
        [
            f"- 日付：{today}",
            f"- 施策：production reel run_id={tags.get('run_id')} format={tags.get('format_type')}",
            "- 根拠にした基準：05-reel-production-specs / production_tags join",
            "- 予測：未確認（公開前 production_tags のみ）",
            f"- 実測：views={metrics.get('views')} skip_rate={metrics.get('skip_rate')} "
            f"avg_watch_sec={metrics.get('avg_watch_sec')} saves={metrics.get('saves')}",
            f"- 差分と理由の仮説：Hook-vs-Hold 診断={diagnosis}",
            "- 基準の修正案：consolidate の playbook-promotion-proposals を人間がレビュー",
            f"- 判定：{'winner' if diagnosis == 'winner' else '判断保留' if diagnosis == 'inconclusive' else '要改善'}",
            "",
        ]
    )


def join_metrics_with_tags(
    metrics_path: Path,
    *,
    vault_root: Path,
    run_id: str | None = None,
    allow_latest_fallback: bool = False,
) -> dict[str, Any]:
    try:
        metrics_raw = metrics_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise FileNotFoundError(f"metrics file not found: {metrics_path}") from exc
    try:
        raw_metrics = json.loads(metrics_raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid metrics JSON: {exc}") from exc
    if not isinstance(raw_metrics, dict):
        raise ValueError("metrics JSON must be an object")
    metrics = parse_post_publish_metrics(raw_metrics)
    metrics_dict = metrics.model_dump()

    tag_dir = vault_root / "state" / "production-tags"
    if not tag_dir.is_dir():
        raise FileNotFoundError(f"no production-tags in {vault_root}")
    key = str(run_id or metrics.run_id or "").strip()
    if not key:
        raise ValueError("run_id required in metrics JSON or --run-id")
    tags: dict[str, Any] | None = None
    sorted_tag_paths = sorted(tag_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in sorted_tag_paths:
        data = _load_production_tags_file(path)
        if data and data.get("run_id") == key:
            tags = data
            break
    if tags is None and allow_latest_fallback:
        for path in sorted_tag_paths:
            data = _load_production_tags_file(path)
            if data:
                tags = data
                break
    if tags is None:
        raise FileNotFoundError(f"no production_tags record for run_id {key!r}")

    tags = validate_production_tags(tags)
    diagnosis = diagnose_hook_vs_hold(tags, metrics)
    record = {
        "run_id": tags.get("run_id"),
        "thread_id": tags.get("thread_id"),
        "tags": tags,
        "metrics": metrics_dict,
        "hook_hold_diagnosis": diagnosis,
        "joined_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    out_dir = vault_root / "state" / "metrics-joins"
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w\-]+", "-", str(tags.get("run_id") or "join")).strip("-")
    out_path = out_dir / f"{stem}.json"
    out_path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    snippet_path = out_dir / f"{stem}-ledger-snippet.md"
    snippet_path.write_text(
        learning_ledger_snippet(tags=tags, metrics=metrics_dict, diagnosis=diagnosis),
        encoding="utf-8",
    )
    record["join_path"] = str(out_path.relative_to(vault_root))
    record["ledger_snippet_path"] = str(snippet_path.relative_to(vault_root))
    record["ledger_snippet"] = learning_ledger_snippet(tags=tags, metrics=metrics_dict, diagnosis=diagnosis)
    return record


def _read_vault_notes(folder: Path, limit: int = 50) -> list[tuple[str, str]]:
    if not folder.is_dir():
        return []
    dated: list[tuple[float, str]] = []
    for path in folder.glob("*.md"):
        try:
            dated.append((path.stat().st_mtime, path.name))
        except OSError:
            continue
    dated.sort(key=lambda item: item[0], reverse=True)
    out: list[tuple[str, str]] = []
    for _, name in dated[:limit]:
        text = _safe_read_utf8(folder / name)
        if text is not None:
            out.append((name, text))
    return out


def _read_metrics_join_files(joins_dir: Path, limit: int = 50) -> list[tuple[str, str]]:
    if not joins_dir.is_dir():
        return []
    dated: list[tuple[float, Path]] = []
    for path in joins_dir.glob("*.json"):
        try:
            dated.append((path.stat().st_mtime, path))
        except OSError:
            continue
    dated.sort(key=lambda item: item[0], reverse=True)
    out: list[tuple[str, str]] = []
    for _, path in dated[:limit]:
        text = _safe_read_utf8(path)
        if text is not None:
            out.append((path.name, text))
    return out


def _failure_themes(text: str) -> list[str]:
    themes: list[str] = []
    for pat in (
        r"REJECTED_SPEC",
        r"BUDGET_EXCEEDED",
        r"PRICING_UNAVAILABLE",
        r"QA_FAILED",
        r"static-slideshow",
        r"character-motion",
        r"cheap stage",
        r"publish GO",
    ):
        if re.search(pat, text, re.IGNORECASE):
            themes.append(pat.lower())
    return themes or ["other"]


def _winner_themes(text: str) -> list[str]:
    if "gate 4" in text.lower() or "gate4" in text.lower():
        return ["gate4_winner"]
    if "gate 2" in text.lower() or "gate2" in text.lower():
        return ["gate2_prototype"]
    return ["winner"]


def consolidate_production_memory(vault_root: Path) -> dict[str, str]:
    """Distill mistakes/winners/joins into index + promotion proposals. Never writes playbooks/ or specs."""
    vault_root = vault_root.expanduser().resolve()
    protected_snapshot = _snapshot_protected_paths(vault_root)

    mistakes = _read_vault_notes(vault_root / "mistakes")
    winners = _read_vault_notes(vault_root / "winners")
    joins = _read_metrics_join_files(vault_root / "state" / "metrics-joins", limit=50)

    fail_counter: Counter[str] = Counter()
    for name, text in mistakes:
        for theme in _failure_themes(text):
            fail_counter[theme] += 1

    win_counter: Counter[str] = Counter()
    for name, text in winners:
        for theme in _winner_themes(text):
            win_counter[theme] += 1

    diagnosis_counter: Counter[str] = Counter()
    for name, raw in joins:
        try:
            data = json.loads(raw)
            diagnosis_counter[str(data.get("hook_hold_diagnosis") or "unknown")] += 1
        except json.JSONDecodeError:
            continue

    state_dir = vault_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    index_path = state_dir / "production-memory-index.md"
    proposals_path = state_dir / "playbook-promotion-proposals.md"

    index_lines = [
        "# Production memory index (distilled)",
        "",
        f"_Generated {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}_",
        "",
        "## Recurring failure themes",
        "",
    ]
    for theme, count in fail_counter.most_common(15):
        index_lines.append(f"- {theme}: {count} (see mistakes/)")
    index_lines.extend(["", "## Winning patterns", ""])
    for theme, count in win_counter.most_common(15):
        index_lines.append(f"- {theme}: {count} (see winners/)")
    index_lines.extend(["", "## Post-publish diagnosis counts", ""])
    for diag, count in diagnosis_counter.most_common():
        index_lines.append(f"- {diag}: {count}")
    breakdown_lines = ["", "## Visual breakdown (6-item) samples", ""]
    breakdown_count = 0
    for name, text in winners:
        parsed = parse_visual_breakdown_from_note(text)
        if not parsed:
            continue
        breakdown_count += 1
        breakdown_lines.append(f"- winners/{name}: pacing={parsed.get('pacing', '')[:40]!r} …")
    if breakdown_count == 0:
        breakdown_lines.append("_No 6-item visual_breakdown blocks in recent winners yet._")
    index_lines.extend(breakdown_lines)
    index_lines.extend(["", "## Source files", ""])
    index_lines.append(f"- mistakes/: {len(mistakes)} recent notes scanned")
    index_lines.append(f"- winners/: {len(winners)} recent notes scanned")
    index_lines.append(f"- state/metrics-joins/: {len(joins)} join records")
    index_path.write_text("\n".join(index_lines) + "\n", encoding="utf-8")

    proposal_lines = [
        "# Playbook promotion proposals (human approval required)",
        "",
        "Do **not** apply automatically. Review each item and edit `playbooks/` or "
        "`workflow/specs/05-reel-production-specs.md` manually after approval.",
        "",
    ]
    if fail_counter.get("character-motion", 0) >= 2:
        proposal_lines.extend(
            [
                "## Proposal: Gate 1 character-motion examples",
                f"- Evidence: {fail_counter['character-motion']} mistakes/ logs mention missing motion/I2V.",
                "- Suggested target: playbooks/canpitch-script-craft.md (human edit only).",
                "- Supporting files: mistakes/ (grep character-motion).",
                "",
            ]
        )
    if win_counter.get("gate4_winner", 0) >= 1:
        proposal_lines.extend(
            [
                "## Proposal: Promote winning join_sfx / voice parameters",
                f"- Evidence: {win_counter['gate4_winner']} Gate 4 winner recipe(s) in winners/.",
                "- Suggested target: 05-reel-production-specs.md §4–§5 (human edit only).",
                "- Supporting files: winners/ + state/metrics-joins/.",
                "",
            ]
        )
    if not len(proposal_lines) > 6:
        proposal_lines.append("_No promotion candidates met threshold this run._\n")
    proposals_path.write_text("\n".join(proposal_lines), encoding="utf-8")

    _assert_protected_unchanged(protected_snapshot)
    return {
        "production_memory_index": str(index_path.relative_to(vault_root)),
        "playbook_promotion_proposals": str(proposals_path.relative_to(vault_root)),
    }


def _snapshot_protected_paths(vault_root: Path) -> dict[Path, str]:
    """Contents of repo spec + vault playbooks/ before consolidation."""
    snapshot: dict[Path, str] = {}
    spec_repo = Path(__file__).resolve().parent.parent / "specs" / PROTECTED_SPEC_FILENAME
    if spec_repo.is_file() and spec_repo.name == PROTECTED_SPEC_FILENAME:
        snapshot[spec_repo] = spec_repo.read_text(encoding="utf-8")
    playbooks = vault_root / PROTECTED_PLAYBOOKS_DIR
    if playbooks.is_dir():
        for path in sorted(playbooks.rglob("*")):
            if path.is_file():
                snapshot[path] = path.read_text(encoding="utf-8")
    return snapshot


def _assert_protected_unchanged(before: Mapping[Path, str]) -> None:
    for path, text in before.items():
        if not path.is_file():
            continue
        if path.read_text(encoding="utf-8") != text:
            raise RuntimeError(f"consolidation illegally modified {path}")


def load_distilled_memory_context(vault_root: Path, *, max_chars: int = 4000) -> list[dict[str, str]]:
    index = vault_root / "state" / "production-memory-index.md"
    if not index.is_file() or not _path_inside_vault(vault_root, index):
        return []
    text = _safe_read_utf8(index)
    if text is None:
        return []
    if len(text) > max_chars:
        text = text[: max_chars - 20] + "\n…[trimmed]"
    return [
        {
            "path": "state/production-memory-index.md",
            "kind": "production_memory_index",
            "content": text,
        }
    ]


def load_winners_context(vault_root: Path, topic: str, *, limit: int = 3, max_chars: int = 6000) -> list[dict[str, str]]:
    folder = vault_root / "winners"
    if not folder.is_dir():
        return []
    topic_norm = topic.casefold()
    by_mtime: list[tuple[float, Path]] = []
    for path in folder.glob("*.md"):
        if not _path_inside_vault(vault_root, path):
            continue
        try:
            by_mtime.append((path.stat().st_mtime, path))
        except OSError:
            continue
    by_mtime.sort(key=lambda item: item[0], reverse=True)
    scored: list[tuple[float, dict[str, str]]] = []
    for mtime, path in by_mtime[: max(limit * 10, limit)]:
        text = _safe_read_utf8(path)
        if text is None:
            continue
        rel = path.relative_to(vault_root).as_posix()
        relevance = 1.0 if topic_norm in text.casefold() else 0.5
        scored.append((mtime * relevance, {"path": rel, "kind": "winners", "content": text}))
    scored.sort(key=lambda item: item[0], reverse=True)
    out: list[dict[str, str]] = []
    remaining = max_chars
    for _, note in scored[:limit]:
        content = note["content"]
        if len(content) > remaining:
            content = content[: max(0, remaining - 12)] + "\n…[trimmed]"
        out.append({**note, "content": content})
        remaining = max(0, remaining - len(content))
        if remaining <= 0:
            break
    return out