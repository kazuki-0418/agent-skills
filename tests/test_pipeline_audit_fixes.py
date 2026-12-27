"""Regression tests for independent pipeline audit fixes (Critical #1 / #3, High #4, #5, #8)."""

from __future__ import annotations

import json
import os
import time
from argparse import Namespace
from unittest.mock import patch

import pytest

from conftest import FIX, PASS, TASK, VALID_DRAFT, put
from critic_reviewer.critic import consume_cli_metadata, parse_cli_output


def envelope(**fields):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, **fields})
from integrations.obsidian import VaultReader
from integrations.obsidian.reader import _TRIMMED
from workflow import build_graph, defaults, initial_state
from workflow.__main__ import main
from workflow.checkpointing import open_sqlite_checkpointer
from workflow.defaults import ClaudeCodeGenerator
from workflow.schemas import TECHNICAL_ARTICLE


def _failure_log_body(index: int) -> str:
    return (
        "---\n"
        "topic: failure\n"
        "tags:\n  - llm-wiki\n  - mistake\n"
        "failures:\n  - status: ESCALATE_HUMAN\n    node: n\n    reason: r\n    missing: []\n"
        f"created: 2026-12-{index:02d}T12:00:00+00:00\n"
        "---\n"
        + ("runtime failure log " * 40)
        + "\n"
    )


def test_permanent_guardrail_loads_full_with_many_failure_logs(vault):
    body = "g" * 2_500
    put(
        vault,
        "mistakes/canpitch-reel-guardrails.md",
        "---\ntopic: canpitch_reel\npinned: true\n---\n" + body + "\n",
    )
    for index in range(1, 16):
        put(vault, f"mistakes/failure-{index:02d}.md", _failure_log_body(index))

    context = VaultReader(vault, max_chars=24_000).load_context(TASK)
    by_path = {item["path"]: item["content"] for item in context}
    guardrail = by_path["mistakes/canpitch-reel-guardrails.md"]
    assert guardrail == body
    assert _TRIMMED not in guardrail


def test_recent_wiki_notes_prefer_frontmatter_date_over_mtime(vault):
    older = put(
        vault,
        "wiki/reel-older-fm.md",
        "---\nreviewed_at: 2026-11-01T10:00:00Z\ntags:\n  - canpitch-reel-script\n---\nOLDER by date\n",
    )
    newer = put(
        vault,
        "wiki/reel-newer-fm.md",
        "---\nreviewed_at: 2026-12-20T10:00:00Z\ntags:\n  - canpitch-reel-script\n---\nNEWER by date\n",
    )
    base = time.time()
    os.utime(older, (base + 100, base + 100))
    os.utime(newer, (base, base))

    notes = VaultReader(vault).recent_wiki_notes(2, reel_scripts_only=True)
    assert [n.path for n in notes] == ["wiki/reel-newer-fm.md", "wiki/reel-older-fm.md"]


def test_generator_retry_prompt_omits_full_vault_and_research():
    state = initial_state(TASK, [], research_questions=[TASK])
    state["vault_context"] = [{"path": "wiki/big.md", "kind": "wiki", "content": "x" * 5000}]
    state["research_context"] = "full research notes " * 200
    state["draft"] = VALID_DRAFT
    state["validation_errors"] = FIX.fix_instructions.split()
    state["history"] = [{"node": "validate_schema_node", "next": "generate_node", "retry_count": 1, "detail": "x"}]

    calls: list[dict] = []

    def fake_cli(*, prompt, **_kwargs):
        calls.append(json.loads(prompt))
        return VALID_DRAFT

    with patch.object(defaults, "run_claude_cli", side_effect=fake_cli):
        ClaudeCodeGenerator()(state, TECHNICAL_ARTICLE)

    assert len(calls) == 1
    payload = calls[0]
    assert payload.get("previous_draft") is not None
    assert "vault_notes" not in payload
    assert "research_context" not in payload
    assert payload["feedback"]["validation_errors"]


def test_generator_after_research_keeps_full_context():
    state = initial_state(TASK, [], research_questions=[TASK])
    state["vault_context"] = [{"path": "wiki/big.md", "kind": "wiki", "content": "vault"}]
    state["research_context"] = "fresh research"
    state["draft"] = VALID_DRAFT
    state["history"] = [{"node": "research_node", "next": "generate_node", "retry_count": 1, "detail": "researched"}]

    calls: list[dict] = []

    def fake_cli(*, prompt, **_kwargs):
        calls.append(json.loads(prompt))
        return VALID_DRAFT

    with patch.object(defaults, "run_claude_cli", side_effect=fake_cli):
        ClaudeCodeGenerator()(state, TECHNICAL_ARTICLE)

    payload = calls[0]
    assert payload["vault_notes"] == state["vault_context"]
    assert payload["research_context"] == "fresh research"
    assert payload["previous_draft"] == VALID_DRAFT


def test_cli_metadata_extraction_from_envelope():
    stdout = envelope(
        result="",
        structured_output=PASS.model_dump(),
        usage={"input_tokens": 10, "output_tokens": 5},
        total_cost_usd=0.42,
        duration_ms=1234,
    )
    parse_cli_output(stdout, structured=True)
    meta = consume_cli_metadata()
    assert meta == {"usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.42, "duration_ms": 1234}


def test_main_wires_generator_and_critic_models(vault, monkeypatch):
    recorded: dict[str, object] = {}

    def capture_build(**kwargs):
        recorded.update(kwargs)
        return build_graph(vault=vault)

    monkeypatch.setattr("workflow.__main__.build_graph", capture_build)
    seed = put(vault, "wiki/seed.md", "---\ntopic: " + TASK + "\n---\nbody\n")

    argv = [
        TASK,
        "--vault",
        str(vault),
        "--researcher-model",
        "research-m",
        "--generator-model",
        "gen-m",
        "--critic-model",
        "crit-m",
    ]

    def fake_cli(*, prompt, json_schema=None, tools=(), **_kwargs):
        if tools:
            return {"notes": "n", "evidence": []}
        if json_schema and "verdict" in json.dumps(json_schema):
            return PASS.model_dump()
        return VALID_DRAFT

    with patch.object(defaults, "run_claude_cli", side_effect=fake_cli):
        with patch("workflow._critic.run_claude_cli", side_effect=fake_cli):
            assert main(argv) in (0, 1)

    assert getattr(recorded.get("researcher"), "model", None) == "research-m"
    assert getattr(recorded.get("generator"), "model", None) == "gen-m"
    backend = getattr(recorded.get("critic"), "backend", None)
    assert getattr(backend, "model", None) == "crit-m"
    assert getattr(recorded.get("critic"), "speculative_words", None) == TECHNICAL_ARTICLE.draft_model.speculative_words
    del seed


def test_checkpoint_resume_continues_instead_of_restarting(tmp_path, vault, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver

    saver = InMemorySaver()
    graph = build_graph(vault=vault, checkpointer=saver)
    config = {"configurable": {"thread_id": "resume-thread"}}

    def fake_cli(*, prompt, json_schema=None, tools=(), **_kwargs):
        if tools:
            return {"notes": "n", "evidence": []}
        return VALID_DRAFT

    monkeypatch.setattr(defaults, "run_claude_cli", fake_cli)
    state = initial_state(TASK, [], research_questions=[TASK])
    for update in graph.stream(state, stream_mode="updates", config=config):
        if "research_node" in update:
            break
    partial_history = list(graph.get_state(config).values["history"])
    assert graph.get_state(config).next

    for _ in graph.stream(None, stream_mode="updates", config=config):
        pass
    resumed_history = graph.get_state(config).values["history"]
    assert resumed_history[: len(partial_history)] == partial_history
    load_count = sum(1 for event in resumed_history if event["node"] == "obsidian_load_node")
    assert load_count == 1


def test_checkpoint_db_persists_thread_state(tmp_path, vault, monkeypatch):
    db = tmp_path / "state.sqlite"

    def fake_cli(*, prompt, json_schema=None, tools=(), **_kwargs):
        if tools:
            return {"notes": "n", "evidence": []}
        return VALID_DRAFT

    monkeypatch.setattr(defaults, "run_claude_cli", fake_cli)
    argv = [TASK, "--vault", str(vault), "--checkpoint-db", str(db), "--thread-id", "audit-fix-thread"]
    assert main(argv) in (0, 1, 2)

    saver = open_sqlite_checkpointer(str(db))
    graph = build_graph(vault=vault, checkpointer=saver)
    snap = graph.get_state({"configurable": {"thread_id": "audit-fix-thread"}})
    assert snap.values.get("task") == TASK