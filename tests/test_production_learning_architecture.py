"""Two-layer production learning: winners/, tags, join-metrics, consolidate."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from conftest import CANPITCH_BRIEF, put
from test_canpitch_reel_domain import REEL, reel_with
from workflow.production import build_production_graph, initial_production_state
from integrations.obsidian import VaultReader
from workflow.production.learning import (
    consolidate_production_memory,
    diagnose_hook_vs_hold,
    join_metrics_with_tags,
)
from workflow.production.vault import load_production_vault_context
from workflow.production.nodes import production_obsidian_write_node
from workflow.production.spec_rules import validate_and_build_manifest


def _graph(vault: Path, **kwargs):
    return build_production_graph(vault=vault, checkpointer=MemorySaver(), **kwargs)


def _prod_state(tmp_path: Path, **kwargs):
    return initial_production_state(
        draft=kwargs.pop("draft", REEL),
        artifact_dir=tmp_path / "art",
        pre_production_brief=CANPITCH_BRIEF,
        spec_profile="w53_plus",
        thread_id="thread-learning-1",
        **kwargs,
    )


def _invoke_to_completion(graph, state, thread: str = "learn"):
    cfg = {"configurable": {"thread_id": thread}}
    result = graph.invoke(state, cfg)
    while graph.get_state(cfg).next:
        result = graph.invoke(Command(resume=True), cfg)
    return result


def test_on_screen_hook_keywords_do_not_bypass_gate1_i2v():
    """Medium #2: hook caption text must not satisfy character-motion / I2V Gate 1."""
    bait = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "短い絵の劇。頭の中の声が文字で見える。",
                "on_screen_text": "Buzzy AIで演技する",
            },
            REEL["beats"][1],
        ]
    )
    manifest, errors = validate_and_build_manifest(
        bait, pre_production_brief=CANPITCH_BRIEF, spec_profile="w53_plus"
    )
    assert manifest is None
    assert any("missing explicit character-motion" in e for e in errors)


def test_vault_load_error_does_not_block_mistake_write(vault, tmp_path):
    """Medium #1: vault_error from load must not skip mistakes/ write."""
    state = _prod_state(tmp_path)
    state["vault_error"] = "simulated load warning"
    state["failures"] = [
        {
            "status": "REJECTED_SPEC",
            "node": "production_spec_gate_node",
            "reason": "test",
            "missing": [],
        }
    ]
    from integrations.obsidian import VaultWriter

    update = production_obsidian_write_node(state, writer=VaultWriter(vault))
    assert update.get("failure_log", "").startswith("mistakes/")
    assert (vault / update["failure_log"]).is_file()


def test_gate2_and_gate4_winners_and_read_back(vault, tmp_path):
    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path))

    assert result["outcome"] == "PASS"
    assert result.get("gate2_winner_log", "").startswith("winners/")
    assert result.get("winner_log", "").startswith("winners/")
    winners = sorted((vault / "winners").glob("*.md"))
    assert len(winners) >= 2
    gate2_text = (vault / result["gate2_winner_log"]).read_text(encoding="utf-8")
    assert "Gate 2" in gate2_text
    assert "Per-cut I2V" in gate2_text
    assert "fal.ai" in gate2_text or "video_model" in gate2_text
    gate4_text = (vault / result["winner_log"]).read_text(encoding="utf-8")
    assert "Gate 4" in gate4_text

    graph2 = _graph(vault)
    loaded = graph2.invoke(_prod_state(tmp_path / "art2"), {"configurable": {"thread_id": "read-win"}})
    paths = {n["path"] for n in loaded.get("vault_context") or []}
    assert any(p.startswith("winners/") for p in paths)


def test_production_tags_emitted(vault, tmp_path):
    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="tags")

    tags = result.get("production_tags") or {}
    assert tags.get("run_id")
    assert tags.get("thread_id") == "thread-learning-1"
    assert tags.get("format_type") == REEL["format_type"]
    assert tags.get("buzzy_cut_count") == 2
    assert tags.get("i2v_cut_count") == 2
    assert tags.get("provider") == "fal.ai"
    tag_dir = vault / "state" / "production-tags"
    assert list(tag_dir.glob("*.json"))
    assert any(tags["run_id"] in p.read_text(encoding="utf-8") for p in tag_dir.glob("*.json"))


def test_join_metrics_hook_vs_hold_and_ledger_snippet(vault, tmp_path):
    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="join")

    metrics = {
        "run_id": result["production_tags"]["run_id"],
        "views": 120,
        "skip_rate": 0.55,
        "avg_watch_sec": 8,
        "saves": 1,
    }
    metrics_path = tmp_path / "metrics.json"
    metrics_path.write_text(json.dumps(metrics), encoding="utf-8")

    joined = join_metrics_with_tags(metrics_path, vault_root=vault)
    assert joined["hook_hold_diagnosis"] == "winner"
    assert "ledger_snippet" in joined
    assert "Hook-vs-Hold" in joined["ledger_snippet"]
    snippet_path = vault / joined["ledger_snippet_path"]
    assert snippet_path.is_file()
    prior = snippet_path.read_text(encoding="utf-8")
    joined2 = join_metrics_with_tags(metrics_path, vault_root=vault)
    assert (vault / joined2["ledger_snippet_path"]).read_text(encoding="utf-8") == prior


def test_join_metrics_inconclusive_low_views(vault, tmp_path):
    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="low-views")
    metrics = {
        "run_id": result["production_tags"]["run_id"],
        "views": 10,
        "skip_rate": 0.9,
        "avg_watch_sec": 2,
        "saves": 0,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(metrics), encoding="utf-8")
    joined = join_metrics_with_tags(path, vault_root=vault)
    assert joined["hook_hold_diagnosis"] == "inconclusive"


def test_diagnose_low_hook():
    tags = {"duration_sec": 12.0}
    assert diagnose_hook_vs_hold(tags, {"views": 200, "skip_rate": 0.85}) == "low_hook"


def test_load_winners_skips_symlink_loop(vault):
    winners = vault / "winners"
    winners.mkdir(parents=True, exist_ok=True)
    a = winners / "loop-a.md"
    b = winners / "loop-b.md"
    try:
        a.symlink_to(b)
        b.symlink_to(a)
    except OSError:
        pytest.skip("symlinks not supported in test environment")

    from workflow.production.learning import load_winners_context

    assert load_winners_context(vault, REEL["title"]) == []


def test_load_winners_skips_non_utf8_and_outside_symlinks(vault, tmp_path):
    (vault / "winners").mkdir(parents=True, exist_ok=True)
    (vault / "winners" / "good.md").write_text("---\ntopic: t\n---\n# winner\n", encoding="utf-8")
    (vault / "winners" / "bad.md").write_bytes(b"\xff\xfe not utf8")
    outside = tmp_path / "secret.txt"
    outside.write_text("outside secret", encoding="utf-8")
    link = vault / "winners" / "escape.md"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not supported in test environment")

    from workflow.production.learning import load_winners_context

    notes = load_winners_context(vault, REEL["title"])
    contents = "\n".join(n["content"] for n in notes)
    assert "winner" in contents
    assert "outside secret" not in contents


def test_join_metrics_requires_run_id_match(vault, tmp_path):
    _invoke_to_completion(graph := _graph(vault), _prod_state(tmp_path), thread="join-key")
    metrics = {"views": 50, "skip_rate": 0.5, "avg_watch_sec": 5, "saves": 0}
    path = tmp_path / "metrics.json"
    path.write_text(json.dumps(metrics), encoding="utf-8")

    with pytest.raises(ValueError, match="run_id required"):
        join_metrics_with_tags(path, vault_root=vault)

    metrics["run_id"] = "00000000-0000-0000-0000-000000000000"
    path.write_text(json.dumps(metrics), encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="no production_tags"):
        join_metrics_with_tags(path, vault_root=vault)


def test_join_metrics_skips_corrupt_tag_files(vault, tmp_path):
    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="corrupt-tags")
    tag_dir = vault / "state" / "production-tags"
    (tag_dir / "corrupt.json").write_text("{not json", encoding="utf-8")
    metrics = {
        "run_id": result["production_tags"]["run_id"],
        "views": 120,
        "skip_rate": 0.55,
        "avg_watch_sec": 8,
        "saves": 1,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(metrics), encoding="utf-8")
    joined = join_metrics_with_tags(path, vault_root=vault)
    assert joined["hook_hold_diagnosis"] == "winner"


def test_malformed_beats_do_not_crash_tag_save(vault, tmp_path):
    state = _prod_state(tmp_path, draft={**REEL, "beats": ["not-a-beat"]})
    state["outcome"] = "REJECTED_SPEC"
    state["failures"] = [
        {"status": "REJECTED_SPEC", "node": "x", "reason": "y", "missing": []},
    ]
    from integrations.obsidian import VaultWriter

    update = production_obsidian_write_node(state, writer=VaultWriter(vault))
    assert update.get("production_tags") is not None


def test_consolidate_writes_index_and_never_touches_playbooks_or_specs(vault, tmp_path):
    spec_repo = Path(__file__).resolve().parents[1] / "workflow/specs/05-reel-production-specs.md"
    spec_before = spec_repo.read_text(encoding="utf-8")
    playbook = vault / "playbooks" / "canpitch-script-craft.md"
    playbook.parent.mkdir(parents=True, exist_ok=True)
    playbook.write_text("# craft\n", encoding="utf-8")
    playbook_mtime = playbook.stat().st_mtime

    put(
        vault,
        "mistakes/prod-fail-1.md",
        "---\ntopic: x\n---\n[REJECTED_SPEC] character-motion missing\n",
    )
    put(
        vault,
        "winners/w1.md",
        "---\ntopic: x\n---\n# Gate 4 winner recipe\n",
    )

    paths = consolidate_production_memory(vault)
    assert (vault / paths["production_memory_index"]).is_file()
    assert (vault / paths["playbook_promotion_proposals"]).is_file()
    index = (vault / paths["production_memory_index"]).read_text(encoding="utf-8")
    assert "failure themes" in index.lower() or "Failure" in index

    graph = _graph(vault)
    loaded = graph.invoke(_prod_state(tmp_path / "after-consolidate"), {"configurable": {"thread_id": "idx"}})
    assert any(
        note.get("path") == "state/production-memory-index.md"
        for note in loaded.get("vault_context") or []
    )

    assert spec_repo.read_text(encoding="utf-8") == spec_before
    time.sleep(0.05)
    assert playbook.stat().st_mtime == playbook_mtime


def test_vault_context_total_chars_within_reader_budget(vault, tmp_path):
    put(vault, "playbooks/huge.md", "# playbook\n" + ("x" * 30_000))
    put(vault, "mistakes/small.md", "---\ntopic: t\n---\nsmall mistake\n")
    (vault / "winners").mkdir(exist_ok=True)
    (vault / "winners" / "w.md").write_text("---\n---\n# Gate 4 winner\n", encoding="utf-8")
    (vault / "state").mkdir(exist_ok=True)
    (vault / "state" / "production-memory-index.md").write_text("# index\n", encoding="utf-8")

    reader = VaultReader(vault, max_chars=2_000)
    ctx = load_production_vault_context(vault, reader, REEL["title"])
    total = sum(len(n.get("content", "")) for n in ctx)
    assert total <= reader.max_chars
    assert any(n.get("kind") == "production_memory_index" for n in ctx)


def test_diagnose_high_hook_low_hold():
    tags = {"duration_sec": 20.0}
    metrics = {"views": 150, "skip_rate": 0.65, "avg_watch_sec": 5, "saves": 0}
    assert diagnose_hook_vs_hold(tags, metrics) == "high_hook_low_hold"


def test_join_metrics_rejects_invalid_skip_rate(vault, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"run_id": "x", "views": 10, "skip_rate": 150}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid metrics"):
        join_metrics_with_tags(path, vault_root=vault)


def test_join_metrics_malformed_json_raises(vault, tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid metrics JSON"):
        join_metrics_with_tags(path, vault_root=vault)


def test_join_metrics_no_fallback_without_opt_in(vault, tmp_path):
    graph = _graph(vault)
    first = _invoke_to_completion(graph, _prod_state(tmp_path), thread="a")
    _invoke_to_completion(_graph(vault), _prod_state(tmp_path / "b"), thread="b")
    metrics = {
        "run_id": first["production_tags"]["run_id"],
        "views": 120,
        "skip_rate": 0.5,
        "avg_watch_sec": 8,
        "saves": 0,
    }
    path = tmp_path / "m.json"
    path.write_text(json.dumps(metrics), encoding="utf-8")
    wrong = {**metrics, "run_id": "deadbeef-dead-beef-dead-beefdeadbeef"}
    path.write_text(json.dumps(wrong), encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        join_metrics_with_tags(path, vault_root=vault)


def test_gate4_winner_write_idempotent_on_reentry(vault, tmp_path):
    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="gate4-idem")
    state = {
        **_prod_state(tmp_path),
        **{k: result[k] for k in ("outcome", "publish_go", "cheap_stage_approved", "production_manifest", "winner_log", "gate2_winner_log", "draft")},
        "winner_log": result["winner_log"],
        "gate2_winner_log": result.get("gate2_winner_log"),
    }
    from integrations.obsidian import VaultWriter

    before = len(list((vault / "winners").glob("*.md")))
    production_obsidian_write_node(state, writer=VaultWriter(vault))
    after = len(list((vault / "winners").glob("*.md")))
    assert after == before


def test_cli_join_metrics_exit_codes(vault, tmp_path):
    from workflow.production.__main__ import main

    graph = _graph(vault)
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="cli-join")
    good = tmp_path / "good.json"
    good.write_text(
        json.dumps(
            {
                "run_id": result["production_tags"]["run_id"],
                "views": 120,
                "skip_rate": 0.55,
                "avg_watch_sec": 8,
                "saves": 1,
            }
        ),
        encoding="utf-8",
    )
    assert main(["--join-metrics", str(good), "--vault", str(vault)]) == 0

    bad = tmp_path / "broken.json"
    bad.write_text("{", encoding="utf-8")
    assert main(["--join-metrics", str(bad), "--vault", str(vault)]) == 2

    missing = tmp_path / "missing.json"
    missing.write_text(
        json.dumps({"run_id": "00000000-0000-0000-0000-000000000000", "views": 1, "skip_rate": 0.5}),
        encoding="utf-8",
    )
    assert main(["--join-metrics", str(missing), "--vault", str(vault)]) == 3


def test_cli_consolidate_exit_zero(vault, tmp_path):
    from workflow.production.__main__ import main

    put(vault, "mistakes/a.md", "---\ntopic: x\n---\nfail\n")
    assert main(["--consolidate", "--vault", str(vault)]) == 0
    assert (vault / "state" / "production-memory-index.md").is_file()