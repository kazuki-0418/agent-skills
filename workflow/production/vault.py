"""Vault mistakes/ learning loop for the production pipeline."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pathlib import Path

from integrations.obsidian import VaultError, VaultReader, VaultWriter

from ..notes import compose_failure
from ..state import Failure
from .learning import (
    build_production_tags,
    compose_winning_recipe,
    load_competitor_research_context,
    load_distilled_memory_context,
    load_winners_context,
    persist_production_tags,
)
from .state import ProductionFailure, ProductionState

_CONTEXT_TRIM_SUFFIX = "\n…[trimmed]"


def production_topic(state: ProductionState) -> str:
    draft = state.get("draft") or {}
    return str(state.get("topic") or draft.get("title") or "canpitch reel production")


def production_task(state: ProductionState) -> str:
    return str(state.get("task") or "canpitch_reel production")


def as_script_failure(record: ProductionFailure) -> Failure:
    """Map production failure statuses into the script ``Failure`` shape for ``compose_failure``."""
    status = record["status"]
    if status not in ("RETRY_RESEARCH", "ESCALATE_HUMAN", "MAX_RETRIES"):
        mapped = {
            "REJECTED_SPEC": "ESCALATE_HUMAN",
            "QA_FAILED": "ESCALATE_HUMAN",
            "BUDGET_EXCEEDED": "ESCALATE_HUMAN",
            "PRICING_UNAVAILABLE": "ESCALATE_HUMAN",
        }.get(status, "MAX_RETRIES")
        reason = f"[{status}] {record['reason']}"
    else:
        mapped = status
        reason = record["reason"]
    return Failure(
        status=mapped,  # type: ignore[typeddict-item]
        node=record["node"],
        reason=reason,
        missing=list(record.get("missing") or []),
    )


def compose_production_failure(
    state: ProductionState,
    failures: Sequence[ProductionFailure],
    *,
    resolved: bool,
) -> tuple[str, dict[str, Any], str]:
    pseudo: dict[str, Any] = {
        "topic": production_topic(state),
        "task": production_task(state),
        "evidence": [],
        "retry_count": 0,
    }
    title, meta, body = compose_failure(
        pseudo,  # type: ignore[arg-type]
        [as_script_failure(item) for item in failures],
        resolved=resolved,
    )
    meta = dict(meta)
    meta["pipeline"] = "canpitch_reel_production"
    if state.get("outcome"):
        meta["production_outcome"] = state["outcome"]
    return title, meta, body


def log_production_failures_to_vault(
    state: ProductionState,
    writer: VaultWriter,
    failures: Sequence[ProductionFailure],
) -> str:
    resolved = state.get("outcome") == "PASS"
    title, meta, body = compose_production_failure(state, failures, resolved=resolved)
    return writer.log_failure(title, meta, body)


def _context_priority(note: dict[str, str]) -> tuple[int, str]:
    kind = note.get("kind") or ""
    if kind == "production_memory_index":
        return (0, note.get("path", ""))
    if kind == "winners":
        return (1, note.get("path", ""))
    if kind == "agents":
        return (2, note.get("path", ""))
    if kind in ("competitor_playbook", "competitor_breakdown"):
        return (2, note.get("path", ""))
    if kind == "playbooks":
        return (3, note.get("path", ""))
    if kind == "wiki":
        return (4, note.get("path", ""))
    if kind == "mistakes":
        return (5, note.get("path", ""))
    return (6, note.get("path", ""))


def trim_vault_context_to_budget(notes: list[dict[str, str]], max_chars: int) -> list[dict[str, str]]:
    """Keep high-priority notes (distilled index, winners) and trim/drop lower-priority items."""
    if max_chars < 1:
        return []
    working = [dict(note) for note in sorted(notes, key=_context_priority)]

    def total_chars() -> int:
        return sum(len(note.get("content", "")) for note in working)

    while working and total_chars() > max_chars:
        low = working[-1]
        content = low.get("content", "")
        overflow = total_chars() - max_chars
        if len(content) > overflow + 40:
            new_len = len(content) - overflow
            low["content"] = content[: max(0, new_len - len(_CONTEXT_TRIM_SUFFIX))] + _CONTEXT_TRIM_SUFFIX
        else:
            working.pop()
    return working


def load_production_vault_context(
    vault_root: Path,
    reader: VaultReader,
    topic: str,
) -> list[dict[str, str]]:
    """mistakes/ via reader plus distilled memory index and recent winners/, capped at ``reader.max_chars``."""
    max_chars = reader.max_chars
    index_budget = min(4_000, max(500, max_chars // 5))
    winners_budget = min(6_000, max(500, max_chars // 4))
    competitor_budget = min(5_000, max(500, max_chars // 5))

    prioritized: list[dict[str, str]] = []
    prioritized.extend(load_distilled_memory_context(vault_root, max_chars=index_budget))
    prioritized.extend(
        load_competitor_research_context(vault_root, max_chars=competitor_budget)
    )
    prioritized.extend(load_winners_context(vault_root, topic, limit=3, max_chars=winners_budget))

    reserved = sum(len(note.get("content", "")) for note in prioritized)
    base_budget = max(1, max_chars - reserved)
    narrowed = VaultReader(reader.root, max_chars=base_budget)
    base = list(narrowed.load_context(topic, []))

    merged = trim_vault_context_to_budget([*prioritized, *base], max_chars)
    return merged


def log_winning_recipe_to_vault(
    state: ProductionState,
    writer: VaultWriter,
    *,
    gate: int,
    thread_id: str | None = None,
) -> str:
    if gate not in (2, 4):
        raise ValueError("gate must be 2 or 4")
    title, meta, body = compose_winning_recipe(state, gate=gate, thread_id=thread_id)  # type: ignore[arg-type]
    return writer.log_winner(title, meta, body)


def save_production_tags_for_run(
    state: ProductionState,
    *,
    vault_root: Path | None,
    thread_id: str | None = None,
    winner_log: str | None = None,
) -> dict[str, Any]:
    tags = build_production_tags(state, thread_id=thread_id, winner_log=winner_log)
    artifact = Path(state["artifact_dir"]) if state.get("artifact_dir") else None
    persist_production_tags(tags, vault_root=vault_root, artifact_dir=artifact)
    return tags


def make_production_failure(
    node: str,
    status: str,
    reason: str,
    *,
    missing: Sequence[str] | None = None,
) -> ProductionFailure:
    return ProductionFailure(
        status=status,
        node=node,
        reason=reason,
        missing=list(missing or []),
    )