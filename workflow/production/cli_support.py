"""Shared CLI helpers for production graphs (resume parsing, stream merge, exit codes)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from langgraph.types import Command


def parse_gate_resume(value: Any) -> bool:
    """Interpret ``Command(resume=…)`` for Gate 2 / publish GO."""
    if value is True:
        return True
    if value is False or value is None:
        return False
    if isinstance(value, dict):
        for key in ("approved", "approve", "publish_go", "go"):
            if key in value:
                return bool(value[key])
        return False
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "yes", "1", "approve", "go"):
            return True
        if lowered in ("false", "no", "0", "reject", "deny"):
            return False
    return bool(value)


def parse_resume_arg(raw: str) -> Any:
    """Parse ``--resume`` / ``--production-resume`` CLI text."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if raw.lower() in ("true", "yes", "1"):
            return True
        if raw.lower() in ("false", "no", "0"):
            return False
        raise ValueError("--resume must be JSON or true/false") from None


def _mark_awaiting_human_gate(state: dict[str, Any]) -> None:
    gate = state.get("next_node")
    if gate == "publish_go_approval_node":
        state["outcome"] = "AWAITING_PUBLISH_GO"
    else:
        state["outcome"] = "AWAITING_CHEAP_APPROVAL"


def merge_stream_update(state: dict[str, Any], node: str, change: Any) -> bool:
    """Merge one ``stream_mode=updates`` chunk. Returns True if an interrupt was seen."""
    if node == "__interrupt__":
        _mark_awaiting_human_gate(state)
        return True
    if not isinstance(change, dict):
        return False
    state.update(change)
    return False


def keyframe_reference_hash(root: Path | str, keyframe_paths: list[str], cut_index: int) -> str:
    """SHA-256 of keyframe bytes for paid I2V idempotency."""
    base = Path(root)
    rel = next((p for p in keyframe_paths if f"keyframe_cut_{cut_index}." in p), None)
    if rel is None and cut_index < len(keyframe_paths):
        rel = keyframe_paths[cut_index]
    if not rel:
        return hashlib.sha256(f"missing_keyframe:{cut_index}".encode()).hexdigest()
    path = base / rel
    if path.is_file():
        return hashlib.sha256(path.read_bytes()).hexdigest()
    return hashlib.sha256(f"missing_path:{rel}".encode()).hexdigest()


def resolve_run_input(
    *,
    snapshot_values: dict[str, Any] | None,
    snapshot_next: tuple[Any, ...] | None,
    fresh_state: dict[str, Any],
    resume_value: Any | None,
) -> Any | None:
    if snapshot_values and not snapshot_next:
        return None
    if snapshot_next:
        if resume_value is None:
            return None
        return Command(resume=resume_value)
    return fresh_state


def production_exit_code(*, outcome: str | None, waiting: bool) -> int:
    if waiting:
        return 0
    if outcome == "PASS":
        return 0
    if outcome in ("AWAITING_CHEAP_APPROVAL", "AWAITING_PUBLISH_GO"):
        return 0
    return 1


def awaiting_message(snapshot_next: tuple[Any, ...] | None) -> str | None:
    if not snapshot_next:
        return None
    node = snapshot_next[0]
    if node == "cheap_stage_approval_node":
        return (
            "Production paused at Gate 2 (cheap-stage approval). "
            'Resume with: --resume true or --production-resume \'{"approved":true}\' '
            "and the same --checkpoint-db --thread-id."
        )
    if node == "publish_go_approval_node":
        return (
            "Production paused at publish GO (Gate 4). "
            'Resume with: --resume true or --production-resume \'{"publish_go":true}\' '
            "and the same --checkpoint-db --thread-id."
        )
    return "Production paused at human gate; pass --resume to continue."