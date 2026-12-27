"""Workflow and routing: required cases 1-5, plus the retry budget and the command line."""

from __future__ import annotations

import json

import pytest
from conftest import (
    COST, ESCALATE, EVIDENCE, FAILURE_MODES, FIX, HEDGED, HEDGED_DRAFT, LOAD, PASS, RESEARCH, TASK,
    UNLINKED_DRAFT, VALID_DRAFT, WRITE, C, G, R, V,
    draft_with, files, finding, frontmatter, research, run, seed, steps, visits,
)  # fmt: skip
from critic_reviewer import critic as critic_module
from critic_reviewer.critic import CriticReview

from workflow import build_graph, defaults
from workflow.__main__ import main
from workflow.graph import route

NOTE = f"{VALID_DRAFT['title']}.md"

# --- Required cases 1-5 ---------------------------------------------------


def test_case_01_happy_path_one_shot_pass(vault):
    result, fakes = run(vault=vault)
    assert [e["node"] for e in result["history"]] == [LOAD, R, G, V, C, WRITE]
    assert result["history"][-1]["next"] == "end"
    assert [len(fake.calls) for fake in fakes.values()] == [1, 1, 1]
    assert result["critic_review"]["verdict"] == "PASS"
    assert (result["outcome"], result["retry_count"]) == ("PASS", 0)
    assert result["needs_human_review"] is False
    assert result["saved_note"] == f"wiki/{NOTE}"
    assert files(vault) == [f"wiki/{NOTE}"]  # and nothing in mistakes/


def test_case_01_happy_path_wiki_hit_skips_research(vault):
    seed(vault, finding())
    result, fakes = run(vault=vault)
    assert [e["node"] for e in result["history"]] == [LOAD, G, V, C, WRITE]
    assert fakes["researcher"].calls == []
    assert result["research_skipped"] is True
    assert result["outcome"] == "PASS"


@pytest.mark.parametrize(
    "script",
    [{"drafts": (draft_with(title="Short"), VALID_DRAFT)}, {"reviews": (FIX, PASS)}],
    ids=["schema violation", "RETRY_GENERATE"],
)
def test_case_02_minor_fix_loop_regenerates_then_passes(vault, script):
    result, fakes = run(vault=vault, **script)
    assert visits(result).count(G) == 2
    assert visits(result).count(R) == 1
    assert len(fakes["generator"].calls) == 2
    assert (result["outcome"], result["retry_count"]) == ("PASS", 1)
    assert files(vault) == [f"wiki/{NOTE}"]


def test_case_03_missing_premise_loop_returns_to_research_and_logs(vault):
    result, fakes = run(vault=vault, reviews=(RESEARCH, PASS))
    assert visits(result) == [R, G, V, C, R, G, V, C]
    assert fakes["researcher"].calls[1][0][0]["research_gaps"] == [COST]
    assert result["outcome"] == "PASS"
    assert files(vault, "wiki") == [NOTE]
    (log,) = files(vault, "mistakes")
    assert result["failure_log"] == f"mistakes/{log}"
    text = (vault / "mistakes" / log).read_text(encoding="utf-8")
    assert "RETRY_RESEARCH" in text and RESEARCH.reason in text and COST in text
    assert frontmatter(vault / "mistakes" / log)["resolved"] is True


@pytest.mark.parametrize("review", [FIX, RESEARCH], ids=["RETRY_GENERATE", "RETRY_RESEARCH"])
def test_case_04_max_retries_escalates_without_writing_to_the_wiki(vault, review):
    result, fakes = run(vault=vault, reviews=(review,))
    assert len(fakes["critic"].calls) == 4  # the first attempt and three retries
    assert (result["outcome"], result["retry_count"]) == ("MAX_RETRIES", 3)
    assert result["needs_human_review"] is True
    assert (result["history"][-1]["node"], result["history"][-1]["next"]) == (WRITE, "end")
    assert not (vault / "wiki").exists()
    assert result["saved_note"] is None
    (log,) = files(vault, "mistakes")
    text = (vault / "mistakes" / log).read_text(encoding="utf-8")
    assert "max_retries (3) reached" in text and review.reason in text
    assert EVIDENCE["source"] in text
    assert frontmatter(vault / "mistakes" / log)["resolved"] is False


def test_case_05_escalate_human_stops_immediately(vault):
    result, fakes = run(vault=vault, reviews=(ESCALATE, PASS))
    assert visits(result) == [R, G, V, C]
    assert [len(fake.calls) for fake in fakes.values()] == [1, 1, 1]
    assert (result["outcome"], result["retry_count"]) == ("ESCALATE_HUMAN", 0)
    assert result["needs_human_review"] is True
    assert ESCALATE.reason in result["human_review_reason"]
    assert not (vault / "wiki").exists()
    (log,) = files(vault, "mistakes")
    assert ESCALATE.reason in (vault / "mistakes" / log).read_text(encoding="utf-8")


# --- Writing happens once, at the end -------------------------------------


def test_all_failures_of_a_run_share_one_log(vault):
    run(vault=vault, reviews=(RESEARCH, FIX, RESEARCH, ESCALATE))
    (log,) = files(vault, "mistakes")
    statuses = [failure["status"] for failure in frontmatter(vault / "mistakes" / log)["failures"]]
    assert statuses == ["RETRY_RESEARCH", "RETRY_RESEARCH", "ESCALATE_HUMAN"]


def test_nothing_is_written_before_the_critic_decides(vault):
    seen = []

    def critic(**_):
        seen.append(files(vault))
        return PASS

    result, _ = run(vault=vault, critic=critic)
    assert seen == [[]]
    assert result["evidence"] == [finding()]  # held in state until then
    assert files(vault) == [f"wiki/{NOTE}"]


def test_workflow_runs_without_a_vault():
    for reviews, needs_human in (((PASS,), False), ((ESCALATE,), True)):
        result, _ = run(reviews=reviews)
        assert result["needs_human_review"] is needs_human
        assert result["saved_note"] is result["failure_log"] is None


# --- Graph ----------------------------------------------------------------


def test_graph_compiles_with_defaults_and_expected_edges():
    edges = {(e.source, e.target) for e in build_graph().get_graph().edges}
    assert edges == {
        ("__start__", LOAD), (LOAD, R), (LOAD, G), (LOAD, WRITE), (R, G), (G, V), (G, WRITE),
        (V, C), (V, G), (V, R), (V, WRITE),
        (C, G), (C, R), (C, WRITE), (WRITE, "__end__"),
    }  # fmt: skip


def test_schema_violation_returns_to_generate_then_passes():
    result, fakes = run(drafts=(draft_with(title="Short"), VALID_DRAFT))
    assert visits(result) == [R, G, V, G, V, C]
    assert steps(result)[2]["next"] == G
    assert "title" in steps(result)[2]["detail"]
    assert len(fakes["critic"].calls) == 1  # the invalid draft never reached the critic
    retry_state = fakes["generator"].calls[1][0][0]
    assert any(error.startswith("title:") for error in retry_state["validation_errors"])
    assert result["validation_errors"] == []
    assert result["retry_count"] == 1
    assert result["needs_human_review"] is False


def test_retry_generate_returns_to_generate_then_passes():
    result, fakes = run(reviews=(FIX, PASS))
    assert visits(result) == [R, G, V, C, G, V, C]
    assert steps(result)[3]["next"] == G
    retry_state = fakes["generator"].calls[1][0][0]
    assert retry_state["critic_review"]["fix_instructions"] == FIX.fix_instructions
    assert result["retry_count"] == 1
    assert result["needs_human_review"] is False


def test_retry_research_returns_to_research_then_passes():
    result, fakes = run(reviews=(RESEARCH, PASS))
    assert visits(result) == [R, G, V, C, R, G, V, C]
    assert fakes["critic"].calls[1][1]["research_context"] == "notes v2"
    assert result["needs_human_review"] is False


@pytest.mark.parametrize("max_retries", [0, 1, 3, 10])
def test_retry_research_stops_at_max_retries(max_retries):
    result, _ = run(reviews=(RESEARCH,), max_retries=max_retries)
    assert visits(result) == [R, G, V, C] * (max_retries + 1)
    critic_routes = [e["next"] for e in result["history"] if e["node"] == C]
    assert critic_routes == [R] * max_retries + [WRITE]
    assert result["retry_count"] == max_retries
    assert result["needs_human_review"] is True
    assert "max_retries" in result["human_review_reason"]
    assert RESEARCH.reason in result["human_review_reason"]


def test_persistent_schema_violation_stops_at_max_retries():
    result, fakes = run(drafts=(draft_with(title="Short"),), max_retries=2)
    assert visits(result) == [R] + [G, V] * 3
    assert fakes["critic"].calls == []
    assert result["needs_human_review"] is True
    assert result["validation_errors"]


def test_all_send_backs_share_one_retry_budget():
    drafts = (draft_with(title="Short"), VALID_DRAFT)
    result, _ = run(drafts=drafts, reviews=(FIX, RESEARCH), max_retries=2)
    assert visits(result) == [R, G, V, G, V, C, G, V, C]
    assert result["retry_count"] == 2
    assert result["needs_human_review"] is True


@pytest.mark.parametrize("target", [R, G])
@pytest.mark.parametrize("retry_count", [0, 4])
def test_loop_edges_refuse_uncounted_or_excess_retries(target, retry_count):
    with pytest.raises(RuntimeError, match="Illegal loop-back"):
        route({"next_node": target, "retry_count": retry_count, "max_retries": 3})


def test_critic_sees_only_review_material():
    _, fakes = run()
    args, kwargs = fakes["critic"].calls[0]
    assert args == ()
    assert set(kwargs) == {
        "requirements",
        "research_context",
        "evidence",
        "draft",
        "domain_criteria",
        "vault_notes",
        "pre_production_brief",
    }  # fmt: skip
    assert kwargs["pre_production_brief"] is None


def test_task_is_the_question_when_there_are_no_requirements():
    result, _ = run(requirements=(), researches=(research("n", finding(TASK)),))
    assert result["wiki_result"]["gaps"] == [TASK]
    assert result["research_gaps"] == []


# --- Missing evidence and speculation -------------------------------------

UNEVIDENCED_DRAFTS = {
    "no evidence field": {k: v for k, v in VALID_DRAFT.items() if k != "evidence"},
    "empty evidence": draft_with(evidence=[]),
    "no claims": draft_with(claims=[]),
    "claim without refs": UNLINKED_DRAFT,
    "dangling ref": draft_with(claims=[{"text": "Retries double the cost.", "evidence_refs": [1]}]),
    "negative ref": draft_with(claims=[{"text": "Retries double the cost.", "evidence_refs": [-1]}]),
    "blank field": draft_with(evidence=[{**EVIDENCE, "excerpt_or_fact": " "}]),
    "invalid source": draft_with(evidence=[{**EVIDENCE, "source": "I read it somewhere"}]),
    "never collected": draft_with(evidence=[{**EVIDENCE, "source": "https://example.com/invented"}]),
    "speculation": HEDGED_DRAFT,
}
unevidenced = pytest.mark.parametrize("draft", UNEVIDENCED_DRAFTS.values(), ids=UNEVIDENCED_DRAFTS.keys())


@unevidenced
def test_unevidenced_draft_returns_to_research_then_passes(draft):
    result, fakes = run(drafts=(draft, VALID_DRAFT))
    assert visits(result) == [R, G, V, R, G, V, C]
    assert steps(result)[2]["next"] == R
    assert steps(result)[2]["detail"].startswith("RETRY_RESEARCH")
    assert fakes["researcher"].calls[1][0][0]["research_gaps"]
    assert result["retry_count"] == 1
    assert result["needs_human_review"] is False


@unevidenced
def test_persistently_unevidenced_draft_stops_at_max_retries(draft):
    result, fakes = run(drafts=(draft,), max_retries=2)
    assert visits(result) == [R, G, V] * 3
    assert [e["next"] for e in steps(result) if e["node"] == V] == [R, R, WRITE]
    assert fakes["critic"].calls == []
    assert result["retry_count"] == 2
    assert result["needs_human_review"] is True
    assert "max_retries" in result["human_review_reason"]


def test_evidence_problem_outranks_a_format_problem():
    result, _ = run(drafts=({**UNLINKED_DRAFT, "title": "Short"}, VALID_DRAFT))
    assert steps(result)[2]["next"] == R


CLAIM = VALID_DRAFT["claims"][0]
MISSHAPEN_DRAFTS = {
    "extra field in claim": draft_with(claims=[{**CLAIM, "note": "x"}]),
    "extra field in evidence": draft_with(evidence=[{**EVIDENCE, "note": "x"}]),
    "claim text of wrong type": draft_with(claims=[{**CLAIM, "text": 123}]),
    "ref of wrong type": draft_with(claims=[{**CLAIM, "evidence_refs": ["0"]}]),
    "source of wrong type": draft_with(evidence=[{**EVIDENCE, "source": 5}]),
    "evidence not a list": draft_with(evidence="https://example.com/langgraph"),
    "claim not an object": draft_with(claims=["Retries stop."]),
    "blank claim text": draft_with(claims=[{**CLAIM, "text": " "}]),
    "claim without text": draft_with(claims=[{"evidence_refs": [0]}]),
    "malformed date": draft_with(evidence=[{**EVIDENCE, "verified_at": "yesterday"}]),
}


@pytest.mark.parametrize("draft", MISSHAPEN_DRAFTS.values(), ids=MISSHAPEN_DRAFTS.keys())
def test_misshapen_claims_or_evidence_are_regenerated_not_researched(draft):
    result, fakes = run(drafts=(draft, VALID_DRAFT))
    assert visits(result) == [R, G, V, G, V, C]
    assert len(fakes["researcher"].calls) == 1


def test_missing_evidence_outranks_a_misshapen_field_and_only_it_becomes_a_gap():
    draft = draft_with(
        claims=[{"text": "Retries double the cost.", "evidence_refs": []}],
        evidence=[{**EVIDENCE, "note": "x"}],
    )
    result, fakes = run(drafts=(draft, VALID_DRAFT))
    assert steps(result)[2]["next"] == R
    (gap,) = fakes["researcher"].calls[1][0][0]["research_gaps"]
    assert "Retries double the cost." in gap
    # The generator still hears about the shape error.
    errors = fakes["generator"].calls[1][0][0]["validation_errors"]
    assert any(error.startswith("evidence.0.note") for error in errors)


@pytest.mark.parametrize(
    ("draft", "text"), [(HEDGED_DRAFT, HEDGED), (UNLINKED_DRAFT, "Retries double the cost.")]
)
def test_retry_research_targets_the_unsupported_text(draft, text):
    _, fakes = run(drafts=(draft, VALID_DRAFT))
    (gap,) = fakes["researcher"].calls[1][0][0]["research_gaps"]
    assert text in gap


def test_critic_flagging_missing_evidence_stops_at_max_retries():
    flagged = CriticReview(
        verdict="RETRY_RESEARCH",
        reason="'Limits' asserts that a human must follow up, which no evidence item supports.",
        missing_requirements=["Who follows up after escalation"],
        fix_instructions="",
    )
    result, fakes = run(reviews=(flagged,), max_retries=1)
    assert [e["next"] for e in steps(result) if e["node"] == C] == [R, WRITE]
    assert fakes["researcher"].calls[1][0][0]["research_gaps"] == ["Who follows up after escalation"]
    assert result["needs_human_review"] is True


# --- Command line, with the Claude CLI call replaced ----------------------


def test_command_line_researches_gaps_then_reuses_the_vault(vault, monkeypatch, capsys):
    calls = []

    def fake_cli(*, system_prompt, prompt, json_schema, tools=(), **_):
        payload = json.loads(prompt)
        calls.append((payload, json_schema))
        if tools:
            return research("notes", finding())
        return PASS.model_dump() if "domain_criteria" in payload else VALID_DRAFT

    monkeypatch.setattr(defaults, "run_claude_cli", fake_cli)
    monkeypatch.setattr(critic_module, "run_claude_cli", fake_cli)
    argv = [TASK, "-r", "Under 500 words", "-q", FAILURE_MODES, "--vault", str(vault)]

    assert main(argv) == 0
    (researcher, schema), (generator, _), (critic, _) = calls
    assert researcher["gaps"] == [FAILURE_MODES]
    assert schema["$defs"]["Finding"]["properties"]["gap"]["enum"] == [FAILURE_MODES]
    assert generator["evidence"] == [EVIDENCE]  # copyable into the draft as is
    assert critic["evidence"] == [finding()]
    output = json.loads(capsys.readouterr().out)
    assert output["research_skipped"] is False
    assert output["saved_note"] == f"wiki/{NOTE}"

    calls.clear()
    assert main(argv) == 0
    assert len(calls) == 2  # generator and critic only
    assert json.loads(capsys.readouterr().out)["research_skipped"] is True


def test_command_line_reports_a_missing_vault(tmp_path, capsys):
    assert main([TASK, "--vault", str(tmp_path / "missing")]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["needs_human_review"] is True
    assert "missing" in output["vault_error"]
