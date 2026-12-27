"""Four-gate canpitch_reel production LangGraph (offline)."""

from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL, reel_with
from workflow.production import build_production_graph, initial_production_state
from workflow.production.cli_support import parse_gate_resume
from workflow.production.qa import _transcript_matches
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.idempotency import IdempotencyCache
from workflow.production.nodes import paid_generation_node
from workflow.production.qa import AlwaysFailVerifier
from workflow.production.providers.constants import FAL_I2V_MODEL
from workflow.production.spec_rules import validate_and_build_manifest

HOOK = REEL["hook_line"]
VOC_EVIDENCE = REEL["evidence"]


def _prod_state(draft=None, tmp_path: Path | None = None, **kwargs):
    return initial_production_state(
        draft=draft or REEL,
        artifact_dir=tmp_path or Path("artifacts_test"),
        pre_production_brief=CANPITCH_BRIEF,
        spec_profile="w53_plus",
        **kwargs,
    )


def _run_until_interrupt(graph, state, thread: str = "t1"):
    cfg = {"configurable": {"thread_id": thread}}
    graph.invoke(state, cfg)
    snap = graph.get_state(cfg)
    assert snap.next, "expected interrupt"
    return cfg, snap


# --- Gate 1 -----------------------------------------------------------------


def test_gate1_rejects_w53_paper_slideshow_without_i2v_acting():
    """W53 accident: picture-drama copy with on-screen text only, no character-motion spec."""
    w53 = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "短い絵の劇。頭の中の声が文字で見える。",
                "on_screen_text": "頭の中の声",
            },
            REEL["beats"][1],
        ]
    )
    manifest, errors = validate_and_build_manifest(
        w53, pre_production_brief=CANPITCH_BRIEF, spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("missing explicit character-motion" in e for e in errors)

    acting = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "短い絵の劇。頭の中の声に合わせ、肩と視線で演技する。",
            },
            REEL["beats"][1],
        ]
    )
    manifest2, errors2 = validate_and_build_manifest(
        acting, pre_production_brief=CANPITCH_BRIEF, spec_profile="w53_plus"
    )
    assert not errors2
    assert manifest2 is not None


def test_gate1_rejects_static_slideshow_direction():
    bad = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "静止画のみを切り替えて2値の口パクと画面全体のズームだけで見せる",
            },
            REEL["beats"][1],
        ]
    )
    manifest, errors = validate_and_build_manifest(
        bad, pre_production_brief=CANPITCH_BRIEF, spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("static-slideshow" in e for e in errors)


def test_gate1_emits_valid_per_cut_manifest():
    manifest, errors = validate_and_build_manifest(
        REEL, pre_production_brief=CANPITCH_BRIEF, spec_profile="w53_plus"
    )
    assert not errors
    assert manifest is not None
    assert len(manifest.cuts) == 2
    assert manifest.cuts[0].is_prototype_cut is True
    assert manifest.provider == "fal.ai"
    assert manifest.video_model == FAL_I2V_MODEL
    assert FAL_I2V_MODEL in manifest.cuts[0].i2v_prompt
    assert manifest.require_video_call_join_sfx is True


# --- Gate 2 interrupt + Gate 3 idempotency ----------------------------------


def test_gate2_interrupt_resumes_without_duplicating_paid_i2v(tmp_path):
    i2v_calls: list[str] = []
    executors = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(calls=i2v_calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    saver = MemorySaver()
    graph = build_production_graph(executors=executors, checkpointer=saver)
    cfg, _ = _run_until_interrupt(graph, _prod_state(tmp_path=tmp_path))

    assert i2v_calls == []
    graph.invoke(Command(resume=True), cfg)
    snap = graph.get_state(cfg)
    assert snap.next, "publish GO interrupt expected"
    assert len(i2v_calls) == 2

    first_count = len(i2v_calls)
    graph.invoke(Command(resume=True), cfg)
    assert len(i2v_calls) == first_count


def test_gate3_idempotency_cache_prevents_duplicate_paid_calls(tmp_path):
    cache = IdempotencyCache(tmp_path / "idem")
    key = cache.paid_key(
        operation="fal_i2v",
        model=FAL_I2V_MODEL,
        prompt="same",
        reference_hash="ref1",
        params={"cut_index": 0, "provider": "fal.ai"},
    )
    cache.put_completed(key, "cut_0_i2v.mp4")
    assert cache.get(key) == "cut_0_i2v.mp4"
    key2 = cache.paid_key(
        operation="fal_i2v",
        model=FAL_I2V_MODEL,
        prompt="same",
        reference_hash="ref1",
        params={"cut_index": 0, "provider": "fal.ai"},
    )
    assert key == key2


def test_gate3_budget_cap_halts_cleanly(tmp_path):
    state = _prod_state(tmp_path=tmp_path, max_credits=5.0)
    state["cheap_stage_approved"] = True
    state["keyframe_paths"] = ["keyframe_cut_0.json", "keyframe_cut_1.json"]
    (tmp_path / "keyframe_cut_0.json").write_text("{}", encoding="utf-8")
    (tmp_path / "keyframe_cut_1.json").write_text("{}", encoding="utf-8")
    state["production_manifest"] = validate_and_build_manifest(
        REEL, pre_production_brief=CANPITCH_BRIEF
    )[0].model_dump()
    update = paid_generation_node(state, executors=default_fake_executors())
    assert update["outcome"] == "BUDGET_EXCEEDED"
    assert update.get("credits_spent", 0.0) == 0.0


def test_gate_resume_rejects_false_approved_dict():
    assert parse_gate_resume({"approved": False}) is False
    assert parse_gate_resume({"approved": True}) is True
    assert parse_gate_resume({"note": "wait"}) is False


def test_transcript_qa_rejects_truncated_line(tmp_path):
    sidecar = tmp_path / "t.json"
    sidecar.write_text(
        '{"lines": ["会議で急に振られて"]}',
        encoding="utf-8",
    )
    errors = _transcript_matches(
        sidecar,
        [REEL["hook_line"] + "。勉強しなきゃ。"],
    )
    assert errors


# --- Gate 4 -----------------------------------------------------------------


def test_gate4_fails_mechanical_qa_when_verifier_fails(tmp_path):
    i2v_calls: list[str] = []
    executors = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(calls=i2v_calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    saver = MemorySaver()
    graph = build_production_graph(executors=executors, verifier=AlwaysFailVerifier(), checkpointer=saver)
    cfg = {"configurable": {"thread_id": "qa-fail"}}
    graph.invoke(_prod_state(tmp_path=tmp_path), cfg)
    graph.invoke(Command(resume=True), cfg)
    snap = graph.get_state(cfg)
    values = snap.values
    assert values.get("outcome") == "QA_FAILED"
    assert values.get("qa_errors")


def test_gate4_publish_go_interrupt_when_qa_passes(tmp_path):
    saver = MemorySaver()
    graph = build_production_graph(checkpointer=saver)
    cfg = {"configurable": {"thread_id": "pub-go"}}
    graph.invoke(_prod_state(tmp_path=tmp_path), cfg)
    graph.invoke(Command(resume=True), cfg)
    snap = graph.get_state(cfg)
    assert snap.next == ("publish_go_approval_node",)
    final = graph.invoke(Command(resume=True), cfg)
    assert final.get("outcome") == "PASS"
    assert final.get("rendered_mp4_path")


def test_sqlite_production_checkpoint_resume(tmp_path):
    from workflow.checkpointing import open_sqlite_checkpointer

    db = tmp_path / "prod.sqlite"
    thread = "sqlite-production"
    cfg = {"configurable": {"thread_id": thread}}
    with open_sqlite_checkpointer(str(db)) as saver:
        graph = build_production_graph(checkpointer=saver)
        graph.invoke(_prod_state(tmp_path=tmp_path / "art"), cfg)
        snap = graph.get_state(cfg)
        assert snap.next
    with open_sqlite_checkpointer(str(db)) as saver:
        graph = build_production_graph(checkpointer=saver)
        graph.invoke(Command(resume=True), cfg)
        snap = graph.get_state(cfg)
        assert snap.next
        values = graph.invoke(Command(resume=True), cfg)
        assert values.get("outcome") == "PASS"