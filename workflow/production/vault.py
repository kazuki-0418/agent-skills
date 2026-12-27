"""Vault mistakes/ learning loop for the production pipeline."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from integrations.obsidian import VaultError, VaultWriter

from ..notes import compose_failure
from ..state import Failure
from .state import ProductionFailure, ProductionState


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