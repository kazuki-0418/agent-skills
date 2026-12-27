"""Structured pre-production brief schema and wiring for canpitch_reel."""

from __future__ import annotations

import json

import pytest

from conftest import CANPITCH_BRIEF, PASS, TASK, run, visits
from workflow import CANPITCH_REEL_SCRIPT
from workflow.domains.canpitch_reel_brief import CanpitchReelPreProductionBrief, load_brief_file
from workflow.nodes import generate_node
from workflow.state import initial_state

EXPLORATORY_BRIEF = {**CANPITCH_BRIEF, "phase": "exploratory"}


def test_brief_schema_accepts_confirmatory_and_exploratory():
    CanpitchReelPreProductionBrief.model_validate(CANPITCH_BRIEF)
    CanpitchReelPreProductionBrief.model_validate(EXPLORATORY_BRIEF)


@pytest.mark.parametrize(
    "payload",
    [
        {**CANPITCH_BRIEF, "guardrails": []},
        {k: v for k, v in CANPITCH_BRIEF.items() if k != "angle"},
        {**CANPITCH_BRIEF, "target_metric": "not_a_metric"},
    ],
)
def test_brief_schema_rejects_invalid_payloads(payload):
    with pytest.raises(ValueError):
        CanpitchReelPreProductionBrief.model_validate(payload)


@pytest.mark.parametrize("field", ("angle", "hypothesis", "format_constraint", "primary_source_evidence"))
@pytest.mark.parametrize("value", ("ab", "   xy   ", "123456789"))
def test_brief_rejects_short_prose_fields(field, value):
    payload = {**CANPITCH_BRIEF, field: value}
    with pytest.raises(ValueError):
        CanpitchReelPreProductionBrief.model_validate(payload)


@pytest.mark.parametrize("field", ("angle", "hypothesis", "format_constraint", "primary_source_evidence"))
def test_brief_accepts_ten_character_prose_fields(field):
    payload = {**CANPITCH_BRIEF, field: "a" * 10}
    CanpitchReelPreProductionBrief.model_validate(payload)


def test_generate_node_escalates_when_brief_angle_too_short():
    short_brief = {**CANPITCH_BRIEF, "angle": "ab"}
    state = initial_state(TASK, pre_production_brief=short_brief, max_retries=0)
    update = generate_node(state, generator=lambda *_: {}, domain=CANPITCH_REEL_SCRIPT)
    assert update["needs_human_review"] is True
    assert "invalid pre_production_brief" in update["human_review_reason"]


def test_load_brief_from_yaml_example(tmp_path):
    example = tmp_path / "brief.yaml"
    example.write_text(
        "phase: exploratory\n"
        "angle: テスト向けの英語会議で固まる人向けの角度説明です。\n"
        "hypothesis: フックを短く切ると skip_rate_3s が下がる。\n"
        "target_metric: skip_rate_3s\n"
        "guardrails:\n  - 誇張フック禁止\n"
        "format_constraint: 手元と文字だけの軽量 inner_voice_picture_drama。\n"
        "primary_source_evidence: SNSで当事者が急に振られた会議の苦労を語った一次引用です。\n",
        encoding="utf-8",
    )
    loaded = load_brief_file(example)
    assert loaded["phase"] == "exploratory"
    assert loaded["target_metric"] == "skip_rate_3s"


def test_load_brief_from_json(tmp_path):
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(CANPITCH_BRIEF), encoding="utf-8")
    assert load_brief_file(path)["target_metric"] == "sends_per_reach"


def test_generate_node_escalates_when_brief_missing():
    state = initial_state(TASK, pre_production_brief=None, max_retries=0)
    update = generate_node(state, generator=lambda *_: {}, domain=CANPITCH_REEL_SCRIPT)
    assert update["needs_human_review"] is True
    assert update["next_node"] == "obsidian_write_node"
    assert "pre_production_brief" in update["human_review_reason"]


def test_graph_skips_validation_when_brief_missing():
    class RefuseGenerator:
        def __call__(self, *_):
            raise AssertionError("generator must not run without a valid brief")

    result, _ = run(
        domain=CANPITCH_REEL_SCRIPT,
        pre_production_brief=None,
        generator=RefuseGenerator(),
        max_retries=0,
    )
    assert result["outcome"] == "ESCALATE_HUMAN"
    assert "validate_schema_node" not in visits(result)
    assert "critic_review_node" not in visits(result)


def test_load_brief_frontmatter_with_separator_in_value(tmp_path):
    body = (
        "---\n"
        "phase: confirmatory\n"
        "angle: 英語会議で急に振られて頭が真っ白になるビジネスパーソン向け。恥と焦りが同時に来る瞬間を軸にする。\n"
        "hypothesis: 冒頭の内面ボイスをそのまま出すと sends_per_reach が改善する。\n"
        "target_metric: sends_per_reach\n"
        'guardrails:\n  - "no --- clickbait"\n'
        "format_constraint: inner_voice_picture_drama の軽量ビジュアルのみ。重い演出は使わない。\n"
        "primary_source_evidence: 前回リールと同じSNSスレの当事者発言をベースにする。\n"
        "---\n"
        "# notes\n"
    )
    path = tmp_path / "brief.md"
    path.write_text(body, encoding="utf-8")
    loaded = load_brief_file(path)
    assert loaded["guardrails"] == ["no --- clickbait"]


def test_brief_gate_rejects_missing_primary_source_evidence():
    incomplete = {k: v for k, v in CANPITCH_BRIEF.items() if k != "primary_source_evidence"}
    state = initial_state(TASK, pre_production_brief=incomplete, max_retries=0)
    update = generate_node(state, generator=lambda *_: {}, domain=CANPITCH_REEL_SCRIPT)
    assert update["needs_human_review"] is True
    assert "invalid pre_production_brief" in update["human_review_reason"]


def test_generator_and_critic_receive_structured_brief():
    from tests import test_canpitch_reel_domain as reel_tests

    captured: dict = {}

    def generator(state, domain):
        captured["generator_brief"] = state.get("pre_production_brief")
        return reel_tests.REEL

    class Critic:
        def __call__(self, **kwargs):
            captured["critic_brief"] = kwargs.get("pre_production_brief")
            return PASS

    result, _ = run(
        domain=CANPITCH_REEL_SCRIPT,
        drafts=(reel_tests.REEL,),
        researches=reel_tests.VOC_RESEARCH,
        pre_production_brief=CANPITCH_BRIEF,
        generator=generator,
        critic=Critic(),
        max_retries=0,
    )
    assert result["outcome"] == "PASS"
    assert captured["generator_brief"] == CANPITCH_BRIEF
    assert captured["critic_brief"] == CANPITCH_BRIEF
    assert captured["generator_brief"]["primary_source_evidence"] == CANPITCH_BRIEF["primary_source_evidence"]
    assert visits(result)[-1] == "critic_review_node"


def test_example_brief_yaml_loads_with_primary_source_evidence():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "workflow/templates/canpitch_reel_brief.example.yaml"
    loaded = load_brief_file(path)
    assert len(loaded["primary_source_evidence"].strip()) >= 10