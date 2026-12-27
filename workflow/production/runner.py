"""Drive a checkpointed production graph from CLI (shared by workflow CLIs)."""

from __future__ import annotations

import sys
from typing import Any

from langgraph.graph.state import CompiledStateGraph

from .cli_support import awaiting_message, merge_stream_update, production_exit_code, resolve_run_input


def run_production_graph(
    graph: CompiledStateGraph,
    *,
    fresh_state: dict[str, Any],
    run_config: dict[str, Any] | None,
    resume_value: Any | None,
    log_prefix: str = "production",
) -> tuple[dict[str, Any], bool]:
    """Stream until pause or end. Returns (state, waiting_on_interrupt)."""
    state = dict(fresh_state)
    waiting = False
    snap = graph.get_state(run_config) if run_config else None
    snapshot_values = dict(snap.values) if snap and snap.values else None
    snapshot_next = snap.next if snap else None

    run_input = resolve_run_input(
        snapshot_values=snapshot_values,
        snapshot_next=snapshot_next,
        fresh_state=fresh_state,
        resume_value=resume_value,
    )
    if snapshot_values:
        state = dict(snapshot_values)

    if run_input is not None:
        for update in graph.stream(run_input, stream_mode="updates", config=run_config):
            for node, change in update.items():
                if merge_stream_update(state, node, change):
                    waiting = True
                elif node != "__interrupt__" and isinstance(change, dict) and change.get("history"):
                    print(f"[{log_prefix}:{node}] {change['history'][-1]['detail']}", file=sys.stderr)

    if run_config:
        final = graph.get_state(run_config)
        if final.values:
            state = dict(final.values)
        waiting = waiting or bool(final.next)
        if waiting and (msg := awaiting_message(final.next)):
            print(f"notice: {msg}", file=sys.stderr)
            if final.next and final.next[0] == "cheap_stage_approval_node":
                state["outcome"] = "AWAITING_CHEAP_APPROVAL"
            elif final.next and final.next[0] == "publish_go_approval_node":
                state["outcome"] = "AWAITING_PUBLISH_GO"
    return state, waiting


def exit_code_for_state(*, outcome: str | None, waiting: bool) -> int:
    return production_exit_code(outcome=outcome, waiting=waiting)