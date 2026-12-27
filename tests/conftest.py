"""Shared fakes and sample data.

Everything is offline: no network, no API keys, no Claude CLI. Only tests marked ``integration``
may start ``claude``.
"""

from __future__ import annotations

import copy
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
import yaml
from critic_reviewer.critic import CriticReview
from pydantic_ai import models

from workflow import build_graph, initial_state

LOAD, WRITE = "obsidian_load_node", "obsidian_write_node"
R, G, V, C = "research_node", "generate_node", "validate_schema_node", "critic_review_node"

TASK = "Explain bounded retries"
FAILURE_MODES = "Cover failure modes"

CANPITCH_BRIEF = {
    "phase": "confirmatory",
    "angle": "英語会議で急に振られて頭が真っ白になるビジネスパーソン向け。恥と焦りが同時に来る瞬間を軸にする。",
    "hypothesis": "冒頭の内面ボイスをそのまま出すと sends_per_reach が改善する。",
    "target_metric": "sends_per_reach",
    "guardrails": ["クリックベイト禁止", "spoken_line でアプリ名を読まない"],
    "format_constraint": "inner_voice_picture_drama の軽量ビジュアルのみ。重い演出は使わない。",
    "primary_source_evidence": (
        "SNS投稿で「英語会議で急に振られて頭が真っ白、あとから案が浮かぶ」と当事者が述べた事例。"
    ),
    "pre_publish_thresholds": None,
    "visual_rules": (
        "主人公は紺のジャケット・黒髪ボブ・自宅デスクの同じ照明。カット間で服と背景を変えない。"
    ),
    "audio_soundscape": {
        "ambient_or_diegetic": "薄い室内ノイズと0.5s video-call join chime",
        "pre_speech_pause": True,
    },
    "i2v_long_segment_justified_cut_indices": [1],
}
EVIDENCE = {
    "claim": "LangGraph stops a run that exceeds its recursion limit",
    "source": "https://example.com/langgraph",
    "excerpt_or_fact": "Raises GraphRecursionError once the recursion limit is reached.",
    "verified_at": "2026-12-01",
}

VALID_DRAFT = {
    "title": "Bounding retry loops in LangGraph workflows",
    "tags": ["langgraph", "reliability"],
    "created": "2026-12-01",
    "wikilinks": ["Retry policy"],
    "audience": "Backend engineers running LLM pipelines",
    "summary": "How to cap send-backs between generator and critic so that a workflow always terminates.",
    "sections": [
        {"heading": "The problem", "body": "A critic that never passes keeps the generator running. " * 3},
        {"heading": "Limits", "body": "A cap trades completeness for termination; a human must follow up. " * 2},
    ],
    "key_takeaways": ["Count every send-back once", "Escalate when the cap is reached"],
    "references": ["https://example.com/langgraph"],
    "claims": [{"text": "A critic that never passes keeps the generator running.", "evidence_refs": [0]}],
    "evidence": [EVIDENCE],
}

PASS = CriticReview(
    verdict="PASS",
    reason="'The problem' covers unbounded loops and 'Limits' covers the retry cap trade-off.",
    missing_requirements=[],
    fix_instructions="",
)
FIX = CriticReview(
    verdict="RETRY_GENERATE",
    reason="Section 'Limits' never says who follows up after escalation.",
    missing_requirements=[],
    fix_instructions="Name the on-call reviewer in section 'Limits'.",
)
RESEARCH = CriticReview(
    verdict="RETRY_RESEARCH",
    reason="The research context has no figures for the cost requirement.",
    missing_requirements=["Cost per retry"],
    fix_instructions="",
)
ESCALATE = CriticReview(
    verdict="ESCALATE_HUMAN",
    reason="Requirement 1 demands public pricing while requirement 2 forbids disclosing it.",
    missing_requirements=[],
    fix_instructions="",
)


def draft_with(**changes):
    return {**VALID_DRAFT, **changes}


HEDGED = "Retries probably cost twice as much as a single run."
HEDGED_DRAFT = draft_with(summary=VALID_DRAFT["summary"] + " " + HEDGED)
UNLINKED_DRAFT = draft_with(claims=[{"text": "Retries double the cost.", "evidence_refs": []}])


@pytest.fixture(autouse=True)
def offline(request, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("tests must not start a subprocess")

    if not request.node.get_closest_marker("integration") and not request.node.get_closest_marker("ffmpeg"):
        monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)


class Script:
    """Fake dependency: returns the scripted values in order, then repeats the last one."""

    def __init__(self, *values):
        self.values = values
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(copy.deepcopy((args, kwargs)))
        return self.values[min(len(self.calls), len(self.values)) - 1]


def finding(gap=FAILURE_MODES, **changes):
    return {"gap": gap, **EVIDENCE, **changes}


def research(notes, *findings):
    return {"notes": notes, "evidence": list(findings)}


FULL_RESEARCH = (research("notes v1", finding()), research("notes v2", finding()))

COST = "Cost per retry"
COST_FINDING = finding(
    COST,
    claim="Each retry repeats the generation call",
    source="https://example.com/cost",
    excerpt_or_fact="A send-back runs generate_node again.",
)


def run(
    *,
    drafts=(VALID_DRAFT,),
    reviews=(PASS,),
    researches=FULL_RESEARCH,
    requirements=(FAILURE_MODES,),
    pre_production_brief=None,
    max_retries=3,
    vault=None,
    **options,
):
    fakes = {
        "researcher": Script(*researches),
        "generator": Script(*drafts),
        "critic": Script(*reviews),
        **options,
    }
    state = initial_state(TASK, requirements, max_retries=max_retries, pre_production_brief=pre_production_brief)
    return build_graph(**fakes, vault=vault).invoke(state), fakes


def steps(result):
    """History between loading and writing. Each of those runs exactly once, first and last."""
    first, *middle, last = result["history"]
    assert (first["node"], last["node"], last["next"]) == (LOAD, WRITE, "end")
    assert not {LOAD, WRITE} & {event["node"] for event in middle}
    return middle


def visits(result):
    return [event["node"] for event in steps(result)]


@pytest.fixture
def vault(tmp_path):
    path = tmp_path / "vault"
    path.mkdir()
    return path


def put(vault, relative, text):
    path = vault / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def seed(vault, *findings, topic=TASK, name="Seeded"):
    """A wiki note written by hand, so reader tests do not depend on the writer."""
    header = yaml.safe_dump({"topic": topic, "evidence": list(findings)}, allow_unicode=True, sort_keys=False)
    return put(vault, f"wiki/{name}.md", f"---\n{header}---\nSeeded body.\n")


def frontmatter(path):
    return yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])


def assert_provenance(path, run_id):
    meta = frontmatter(path)
    assert meta["critic_verdict"] == "PASS"
    assert meta["source_run_id"] == run_id
    assert meta["reviewed_at"].endswith("Z")
    reviewed_at = datetime.fromisoformat(meta["reviewed_at"])
    assert reviewed_at.utcoffset() == timedelta(0)
    assert abs(datetime.now(timezone.utc) - reviewed_at) < timedelta(minutes=1)


def files(vault, folder="."):
    """Every file in the folder, temporary ones included. Only the generated index is left out."""
    base = vault / folder
    return sorted(
        path.relative_to(base).as_posix()
        for path in base.rglob("*")
        if path.is_file() and path.name != "index.md"
    )
