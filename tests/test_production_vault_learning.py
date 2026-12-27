"""Production mistakes/ vault learning loop (offline)."""

from __future__ import annotations

from pathlib import Path

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from conftest import CANPITCH_BRIEF, files, frontmatter
from integrations.obsidian import VaultReader
from test_canpitch_reel_domain import REEL, reel_with
from workflow.production import build_production_graph, initial_production_state
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.qa import AlwaysFailVerifier
def _graph(vault: Path, **kwargs):
    return build_production_graph(vault=vault, checkpointer=MemorySaver(), **kwargs)


def _prod_state(tmp_path: Path, **kwargs):
    return initial_production_state(
        draft=kwargs.pop("draft", REEL),
        artifact_dir=tmp_path / "art",
        pre_production_brief=CANPITCH_BRIEF,
        spec_profile="w53_plus",
        **kwargs,
    )


def _mistake_logs(vault: Path) -> list[Path]:
    folder = vault / "mistakes"
    if not folder.is_dir():
        return []
    return sorted(folder.glob("*.md"), key=lambda p: p.name)


def _invoke_to_completion(graph, state, thread: str = "vault-test"):
    cfg = {"configurable": {"thread_id": thread}}
    result = graph.invoke(state, cfg)
    while graph.get_state(cfg).next:
        result = graph.invoke(Command(resume=True), cfg)
    return result


def test_gate1_spec_rejection_writes_mistakes_and_failure_log(vault, tmp_path):
    bad = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "短い絵の劇。頭の中の声が文字で見える。",
            },
            REEL["beats"][1],
        ]
    )
    graph = _graph(vault)
    result = graph.invoke(_prod_state(tmp_path, draft=bad), {"configurable": {"thread_id": "g1"}})

    assert result["outcome"] == "REJECTED_SPEC"
    assert result["failures"]
    assert result["failure_log"] is not None
    assert result["failure_log"].startswith("mistakes/")
    logs = _mistake_logs(vault)
    assert len(logs) == 1
    text = logs[0].read_text(encoding="utf-8")
    assert "[REJECTED_SPEC]" in text or "REJECTED_SPEC" in text
    assert frontmatter(logs[0])["pipeline"] == "canpitch_reel_production"


def test_gate2_cheap_stage_rejection_writes_mistakes(vault, tmp_path):
    graph = _graph(vault)
    cfg = {"configurable": {"thread_id": "g2"}}
    graph.invoke(_prod_state(tmp_path), cfg)
    assert graph.get_state(cfg).next

    result = graph.invoke(Command(resume=False), cfg)
    assert result["outcome"] == "MAX_RETRIES"
    assert result["failure_log"]
    text = (vault / result["failure_log"]).read_text(encoding="utf-8")
    assert "cheap stage human rejection" in text


def test_gate3_budget_exceeded_writes_mistakes(vault, tmp_path):
    graph = _graph(vault)
    cfg = {"configurable": {"thread_id": "g3"}}
    state = _prod_state(tmp_path, max_credits=1.0)
    graph.invoke(state, cfg)
    result = graph.invoke(Command(resume=True), cfg)

    assert result["outcome"] == "BUDGET_EXCEEDED"
    assert result["failure_log"]
    assert (vault / result["failure_log"]).read_text(encoding="utf-8")
    assert any(f["status"] == "BUDGET_EXCEEDED" for f in result["failures"])


def test_gate3_ambiguous_api_writes_mistakes(vault, tmp_path):
    from workflow.production.budget import AmbiguousPaidAPIError

    class BoomI2V(FakeI2VGenerator):
        def generate_clip(self, cut, *, artifact_dir, reference_hash, fal_request=None):
            raise AmbiguousPaidAPIError("duplicate charge id")

    executors = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=BoomI2V(),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    graph = _graph(vault, executors=executors)
    cfg = {"configurable": {"thread_id": "g3-api"}}
    graph.invoke(_prod_state(tmp_path), cfg)
    result = graph.invoke(Command(resume=True), cfg)

    assert result["outcome"] == "MAX_RETRIES"
    assert result["failure_log"]
    assert "ambiguous paid API" in (vault / result["failure_log"]).read_text(encoding="utf-8")


def test_gate4_qa_failure_writes_mistakes(vault, tmp_path):
    graph = _graph(vault, verifier=AlwaysFailVerifier())
    result = _invoke_to_completion(graph, _prod_state(tmp_path), thread="g4-qa")

    assert result["outcome"] == "QA_FAILED"
    assert result["failure_log"]
    assert "[QA_FAILED]" in (vault / result["failure_log"]).read_text(encoding="utf-8")


def test_gate4_publish_go_rejection_writes_mistakes(vault, tmp_path):
    graph = _graph(vault)
    cfg = {"configurable": {"thread_id": "g4-pub"}}
    graph.invoke(_prod_state(tmp_path), cfg)
    graph.invoke(Command(resume=True), cfg)
    result = graph.invoke(Command(resume=False), cfg)

    assert result["outcome"] == "MAX_RETRIES"
    assert result["failure_log"]
    assert "publish GO human rejection" in (vault / result["failure_log"]).read_text(encoding="utf-8")


def test_subsequent_production_run_loads_logged_mistake(vault, tmp_path):
    bad = reel_with(
        beats=[
            {
                **REEL["beats"][0],
                "visual_emotion_reason": "短い絵の劇。頭の中の声が文字で見える。",
            },
            REEL["beats"][1],
        ]
    )
    graph = _graph(vault)
    graph.invoke(_prod_state(tmp_path, draft=bad), {"configurable": {"thread_id": "read1"}})

    graph = _graph(vault)
    good_state = _prod_state(tmp_path / "art2")
    loaded = graph.invoke(good_state, {"configurable": {"thread_id": "read2"}})

    topic = REEL["title"]
    assert loaded.get("vault_context")
    joined = "\n".join(note.get("content", "") for note in loaded["vault_context"])
    assert "REJECTED_SPEC" in joined or "character-motion" in joined

    reader = VaultReader(vault)
    script_ctx = reader.load_context(topic, [])
    assert script_ctx
    assert any("REJECTED_SPEC" in note.get("content", "") for note in script_ctx)