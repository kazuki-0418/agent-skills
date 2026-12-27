"""AI slop prevention, Muse competitor read-back, and 6-item visual breakdown."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import CANPITCH_BRIEF, put
from test_canpitch_reel_domain import REEL, reel_with
from integrations.obsidian import VaultReader
from workflow.production.budget import BudgetGuard, BudgetExceededError
from workflow.production.learning import (
    consolidate_production_memory,
    load_competitor_research_context,
    parse_visual_breakdown_from_note,
)
from workflow.production.learning_schemas import VisualBreakdown6Items
from workflow.production.qa import MechanicalRenderVerifier
from workflow.production.spec_rules import (
    MAX_I2V_RETRIES_PER_CUT,
    validate_and_build_manifest,
)
from workflow.production.vault import load_production_vault_context, trim_vault_context_to_budget


def _brief(**overrides):
    return {**CANPITCH_BRIEF, **overrides}


def test_gate1_rejects_uniform_mechanical_pacing():
    uniform_beats = [
        {**REEL["beats"][0], "timing_sec": "0-3.5"},
        {**REEL["beats"][1], "timing_sec": "3.5-7"},
        {
            **REEL["beats"][0],
            "timing_sec": "7-10.5",
            "spoken_line": "Third beat with acting and視線の動き",
            "visual_emotion_reason": "肩と視線で緊張を見せる演技カット",
        },
    ]
    draft = reel_with(beats=uniform_beats)
    manifest, errors = validate_and_build_manifest(
        draft, pre_production_brief=_brief(), spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("uniform mechanical shot lengths" in e for e in errors)


def test_gate1_passes_non_uniform_pacing():
    manifest, errors = validate_and_build_manifest(
        REEL, pre_production_brief=_brief(), spec_profile="w53_plus"
    )
    assert not errors
    assert manifest is not None


def test_gate1_rejects_long_i2v_without_justification():
    draft = reel_with(beats=[REEL["beats"][0], {**REEL["beats"][1], "timing_sec": "3-12"}])
    manifest, errors = validate_and_build_manifest(
        draft, pre_production_brief=_brief(i2v_long_segment_justified_cut_indices=[]), spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("clean trim guidance" in e for e in errors)


def test_gate1_rejects_missing_visual_rules():
    manifest, errors = validate_and_build_manifest(
        REEL, pre_production_brief=_brief(visual_rules=None), spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("visual_rules" in e for e in errors)


def test_gate1_allows_remotion_overlay_caption_with_logo_word():
    ok = reel_with(
        beats=[
            {**REEL["beats"][0], "on_screen_text": "Our logo refresh timeline"},
            REEL["beats"][1],
        ]
    )
    manifest, errors = validate_and_build_manifest(
        ok, pre_production_brief=_brief(), spec_profile="w53_plus"
    )
    assert not errors
    assert manifest is not None


def test_gate1_allows_spoken_line_mentioning_interface_without_i2v_text():
    ok = reel_with(
        beats=[
            REEL["beats"][0],
            {
                **REEL["beats"][1],
                "spoken_line": "The user interface rollout is next quarter — let me explain.",
                "visual_emotion_reason": "肩と視線で落ち着いて説明する演技。I2V continuous motion",
            },
        ]
    )
    manifest, errors = validate_and_build_manifest(
        ok, pre_production_brief=_brief(), spec_profile="w53_plus"
    )
    assert not errors
    assert manifest is not None


def test_gate1_rejects_visual_direction_staging_logo_in_frame():
    bad = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "ノートPCの画面に会社ロゴが映る。視線と肩の演技。",
            },
            REEL["beats"][1],
        ]
    )
    manifest, errors = validate_and_build_manifest(
        bad, pre_production_brief=_brief(), spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("in-frame" in e.lower() or "Remotion" in e for e in errors)


def test_gate1_rejects_i2v_inframe_text_request():
    bad = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "映像内に readable text を描画して字幕を見せる。視線の動きあり",
            },
            REEL["beats"][1],
        ]
    )
    manifest, errors = validate_and_build_manifest(
        bad, pre_production_brief=_brief(), spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("in-frame text" in e.lower() or "Remotion" in e for e in errors)


def test_gate1_rejects_vacuum_tts_soundscape():
    manifest, errors = validate_and_build_manifest(
        REEL,
        pre_production_brief=_brief(audio_soundscape=None),
        spec_profile="w53_plus",
    )
    assert manifest is None
    assert any("audio_soundscape" in e for e in errors)

    manifest2, errors2 = validate_and_build_manifest(
        REEL,
        pre_production_brief=_brief(
            audio_soundscape={
                "ambient_or_diegetic": "薄い室内ノイズと0.5s video-call join chime",
                "pre_speech_pause": False,
            }
        ),
        spec_profile="w53_plus",
    )
    assert manifest2 is None
    assert any("pre_speech_pause" in e for e in errors2)


def test_gate1_anti_repetition_same_hook_in_vault():
    vault_note = {
        "path": "winners/prior.md",
        "kind": "winners",
        "content": f"format_type {REEL['format_type']} hook {REEL['hook_line']}",
    }
    manifest, errors = validate_and_build_manifest(
        REEL,
        pre_production_brief=_brief(),
        spec_profile="w53_plus",
        vault_context=[vault_note],
    )
    assert manifest is None
    assert any("anti-repetition" in e for e in errors)


def test_gate4_publish_meta_and_made_with_ai(tmp_path):
    verifier = MechanicalRenderVerifier()
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=_brief())
    assert manifest is not None
    mp4 = tmp_path / "fake.mp4"
    mp4.write_bytes(b"FAKE")
    meta = {
        "width": 1080,
        "height": 1920,
        "duration_sec": 12.0,
        "has_audio": True,
        "join_chime_peak_db": -10.0,
        "transcript_path": str(tmp_path / "t.json"),
        "mute_first_3s_pass": False,
        "sound_on_opening_pass": True,
        "made_with_ai": True,
        "is_ai_generated": True,
    }
    (tmp_path / "t.json").write_text(json.dumps({"lines": manifest.expected_spoken_lines}), encoding="utf-8")
    mp4.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    kdir = tmp_path / "kf"
    kdir.mkdir()
    for name in ("keyframe_cut_0.json", "keyframe_cut_1.json"):
        (kdir / name).write_text(
            json.dumps({"safe_zone_ok": True, "safe_zone_samples": {"0.0": True, "1.0": True, "3.0": True}}),
            encoding="utf-8",
        )
    errors = verifier.verify(
        mp4,
        manifest=manifest.model_dump(),
        expected_lines=manifest.expected_spoken_lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert any("mute_first_3s_pass" in e for e in errors)

    meta["mute_first_3s_pass"] = True
    meta["made_with_ai"] = False
    meta["is_ai_generated"] = False
    mp4.with_suffix(".meta.json").write_text(json.dumps(meta), encoding="utf-8")
    errors2 = verifier.verify(
        mp4,
        manifest=manifest.model_dump(),
        expected_lines=manifest.expected_spoken_lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert any("made_with_ai" in e for e in errors2)


def test_gate4_rejects_contradictory_ai_label_flags(tmp_path):
    verifier = MechanicalRenderVerifier()
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=_brief())
    assert manifest is not None
    mp4 = tmp_path / "fake.mp4"
    mp4.write_bytes(b"FAKE")
    kdir = tmp_path / "kf"
    kdir.mkdir()
    for name in ("keyframe_cut_0.json", "keyframe_cut_1.json"):
        (kdir / name).write_text(
            json.dumps({"safe_zone_ok": True, "safe_zone_samples": {"0.0": True, "1.0": True, "3.0": True}}),
            encoding="utf-8",
        )
    (tmp_path / "t.json").write_text(json.dumps({"lines": manifest.expected_spoken_lines}), encoding="utf-8")
    base_meta = {
        "width": 1080,
        "height": 1920,
        "duration_sec": 12.0,
        "has_audio": True,
        "join_chime_peak_db": -10.0,
        "transcript_path": str(tmp_path / "t.json"),
        "mute_first_3s_pass": True,
        "sound_on_opening_pass": True,
    }
    contradictory = {**base_meta, "made_with_ai": True, "is_ai_generated": False}
    mp4.with_suffix(".meta.json").write_text(json.dumps(contradictory), encoding="utf-8")
    errors = verifier.verify(
        mp4,
        manifest=manifest.model_dump(),
        expected_lines=manifest.expected_spoken_lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert any("is_ai_generated explicitly false" in e for e in errors)

    postiz_only = {**base_meta, "made_with_ai": True}
    mp4.with_suffix(".meta.json").write_text(json.dumps(postiz_only), encoding="utf-8")
    assert not verifier.verify(
        mp4,
        manifest=manifest.model_dump(),
        expected_lines=manifest.expected_spoken_lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )

    graph_only = {**base_meta, "is_ai_generated": True}
    mp4.with_suffix(".meta.json").write_text(json.dumps(graph_only), encoding="utf-8")
    assert not verifier.verify(
        mp4,
        manifest=manifest.model_dump(),
        expected_lines=manifest.expected_spoken_lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )


def test_max_i2v_retries_per_cut_cap():
    assert MAX_I2V_RETRIES_PER_CUT == 3
    guard = BudgetGuard(max_credits=100.0, per_cut_retry_limit=3)
    guard.record_retry("cut_0")
    guard.record_retry("cut_0")
    guard.record_retry("cut_0")
    with pytest.raises(BudgetExceededError, match="alternate angle"):
        guard.record_retry("cut_0")


def test_competitor_research_read_back_present(vault):
    put(
        vault,
        "playbooks/canpitch-winning-structures.md",
        "# Winning\n\n## 成功事例\nZoom hook then reaction.\n\n## 失敗パターン\nStatic slideshow.\n",
    )
    put(
        vault,
        "04-research/canpitch-reel-primary-breakdowns-2026.md",
        "## 視聴者の心が動いた瞬間\nコメントで「自分だけ」と書かれた秒。\n",
    )
    notes = load_competitor_research_context(vault, max_chars=4000)
    paths = {n["path"] for n in notes}
    assert "playbooks/canpitch-winning-structures.md" in paths
    assert any(p.startswith("04-research/canpitch-reel-primary-breakdowns") for p in paths)
    blob = "\n".join(n["content"] for n in notes)
    assert "成功事例" in blob
    assert "失敗パターン" in blob
    assert "視聴者の心が動いた瞬間" in blob


def test_competitor_research_missing_files_graceful(vault):
    assert load_competitor_research_context(vault, max_chars=1000) == []


def test_competitor_research_symlink_loop_skipped(vault, tmp_path):
    outside = tmp_path / "secret.md"
    outside.write_text("## 成功事例\nleak\n", encoding="utf-8")
    link = vault / "playbooks/canpitch-winning-structures.md"
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(outside)
        os.symlink(link, vault / "playbooks/loop.md")
    except OSError:
        pytest.skip("symlink not permitted in environment")
    notes = load_competitor_research_context(vault, max_chars=2000)
    assert not any("leak" in n.get("content", "") for n in notes)


def test_vault_context_respects_global_max_chars(vault):
    put(
        vault,
        "playbooks/canpitch-winning-structures.md",
        "## 成功事例\n" + ("x" * 20_000),
    )
    reader = VaultReader(vault, max_chars=800)
    ctx = load_production_vault_context(vault, reader, "unrelated topic")
    total = sum(len(n["content"]) for n in ctx)
    assert total <= 800


def test_trim_vault_context_to_budget():
    notes = [
        {"path": "a", "kind": "production_memory_index", "content": "a" * 100},
        {"path": "b", "kind": "wiki", "content": "b" * 100},
    ]
    trimmed = trim_vault_context_to_budget(notes, max_chars=120)
    assert sum(len(n["content"]) for n in trimmed) <= 120


def test_visual_breakdown_schema():
    model = VisualBreakdown6Items(
        pacing="2s/4s alternation",
        framing_z_axis="MCU on eyes, shallow Z",
        eyeline_reaction="downbeat then camera snap",
        vertical_stack="eyes top third, caption lower third",
        audio_silence="0.3s breath before hook",
        emotional_peak="name-called freeze — comments cite relatability",
    )
    assert model.pacing.startswith("2s")


def test_winner_visual_breakdown_round_trip():
    from workflow.production.learning import compose_winning_recipe
    from workflow.production.state import ProductionState

    breakdown = {
        "pacing": "staccato 2s",
        "framing_z_axis": "MCU",
        "eyeline_reaction": "look away",
        "vertical_stack": "eyes / hero / captions lower third",
        "audio_silence": "room tone",
        "emotional_peak": "name called — DM proof",
    }
    state: ProductionState = {
        "draft": REEL,
        "artifact_dir": "/tmp",
        "production_manifest": validate_and_build_manifest(REEL, pre_production_brief=_brief())[0].model_dump(),
        "visual_breakdown": breakdown,
        "topic": "test",
    }
    _, _, body = compose_winning_recipe(state, gate=4, thread_id="t1")
    parsed = parse_visual_breakdown_from_note(body)
    assert parsed == breakdown


def test_parse_visual_breakdown_legacy_and_winner_format():
    modern = """
## Visual breakdown (6 items)
- pacing: fast staccato
- framing_z_axis: tight MCU
- eyeline_reaction: glance off-axis
- vertical_stack: eyes / torso / captions
- audio_silence: room tone under VO
- emotional_peak: hook line lands — DM proof
"""
    parsed = parse_visual_breakdown_from_note(modern)
    assert parsed is not None
    VisualBreakdown6Items.model_validate(parsed)

    legacy = """
Winning reel notes (pre-schema)
カット尺: uneven 1.5–3s alternating
ショットサイズと Z 軸: MCU with shallow depth
視線: delayed reaction to name-call
縦配置: eyes upper third, captions lower safe zone
音と間: room tone plus chime then breath pause
視聴者の心が動いた: comments cite 「自分だけ」 moment
"""
    legacy_parsed = parse_visual_breakdown_from_note(legacy)
    assert legacy_parsed is not None
    VisualBreakdown6Items.model_validate(legacy_parsed)


def test_consolidate_index_lists_visual_breakdown(vault):
    put(
        vault,
        "winners/sample.md",
        """## Visual breakdown (6 items)
- pacing: a
- framing_z_axis: b
- eyeline_reaction: c
- vertical_stack: d
- audio_silence: e
- emotional_peak: f
""",
    )
    paths = consolidate_production_memory(vault)
    index = (vault / paths["production_memory_index"]).read_text(encoding="utf-8")
    assert "Visual breakdown (6-item)" in index


def test_manifest_emits_slop_fields():
    manifest, errors = validate_and_build_manifest(REEL, pre_production_brief=_brief())
    assert not errors and manifest is not None
    assert manifest.max_i2v_retries_per_cut == 3
    assert manifest.visual_rules
    assert manifest.audio_soundscape is not None
    assert manifest.made_with_ai_required is True


def test_production_run_populates_visual_breakdown_in_winners_and_tags(vault, tmp_path):
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Command

    from conftest import CANPITCH_BRIEF
    from workflow.production import build_production_graph, initial_production_state

    graph = build_production_graph(vault=vault, checkpointer=MemorySaver())
    state = initial_production_state(
        draft=REEL,
        artifact_dir=tmp_path / "art",
        pre_production_brief=CANPITCH_BRIEF,
        spec_profile="w53_plus",
        thread_id="visual-breakdown-e2e",
    )
    cfg = {"configurable": {"thread_id": "visual-breakdown-e2e"}}
    result = graph.invoke(state, cfg)
    while graph.get_state(cfg).next:
        result = graph.invoke(Command(resume=True), cfg)
    assert result["outcome"] == "PASS"
    tags = result.get("production_tags") or {}
    assert tags.get("visual_breakdown")
    VisualBreakdown6Items.model_validate(tags["visual_breakdown"])
    winner_rel = result.get("winner_log")
    assert winner_rel
    body = (vault / winner_rel).read_text(encoding="utf-8")
    assert "## Visual breakdown (6 items)" in body
    assert parse_visual_breakdown_from_note(body) is not None
