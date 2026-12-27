"""Wire the nodes into a bounded LangGraph loop."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from integrations.obsidian import DEFAULT_MAX_CHARS, VaultReader, VaultWriter

from .nodes import (
    Critic,
    Generator,
    Researcher,
    critic_review_node,
    generate_node,
    obsidian_load_node,
    obsidian_write_node,
    research_node,
    validate_schema_node,
)
from .schemas import TECHNICAL_ARTICLE, DomainSpec
from .state import DEFAULT_MAX_RETRIES, WorkflowState

_LOOP_TARGETS = {"research_node", "generate_node"}


def route(state: WorkflowState) -> str:
    """Follow the node's decision, re-checking the retry cap on every loop-back edge.

    Nodes already escalate at the cap, so the error is reachable only if a custom
    node loops without counting correctly.
    """
    target = state["next_node"]
    retries = state.get("retry_count", 0)
    limit = state.get("max_retries", DEFAULT_MAX_RETRIES)
    if target in _LOOP_TARGETS and not 0 < retries <= limit:
        raise RuntimeError(f"Illegal loop-back to {target}: retry_count={retries}, max_retries={limit}")
    return target


def build_graph(
    *,
    domain: DomainSpec = TECHNICAL_ARTICLE,
    researcher: Researcher | None = None,
    generator: Generator | None = None,
    critic: Critic | None = None,
    vault: str | Path | None = None,
    context_chars: int = DEFAULT_MAX_CHARS,
    checkpointer: Any = None,
) -> CompiledStateGraph:
    """Compile the workflow. Omitted agents use the Claude Code CLI subscription.

    ``vault`` is an existing Obsidian vault. Without it nothing is reused or saved, and
    every run researches all its questions. ``context_chars`` caps the notes loaded from
    it and, separately, the evidence reused from it.
    """
    reader = None if vault is None else VaultReader(vault, max_chars=context_chars)
    writer = None if vault is None else VaultWriter(vault)

    graph = StateGraph(WorkflowState)
    graph.add_node("obsidian_load_node", partial(obsidian_load_node, reader=reader, writer=writer, domain=domain))
    graph.add_node("research_node", partial(research_node, researcher=researcher, reader=reader, domain=domain))
    graph.add_node("generate_node", partial(generate_node, generator=generator, domain=domain))
    graph.add_node("validate_schema_node", partial(validate_schema_node, domain=domain))
    graph.add_node("critic_review_node", partial(critic_review_node, critic=critic, domain=domain))
    graph.add_node("obsidian_write_node", partial(obsidian_write_node, writer=writer, domain=domain))

    graph.add_edge(START, "obsidian_load_node")
    # Forward edges, so the retry check in route() does not apply. An unusable vault goes straight to the end.
    graph.add_conditional_edges(
        "obsidian_load_node",
        lambda state: state["next_node"],
        ["research_node", "generate_node", "obsidian_write_node"],
    )
    graph.add_edge("research_node", "generate_node")
    graph.add_conditional_edges(
        "generate_node",
        lambda state: state["next_node"],
        ["validate_schema_node", "obsidian_write_node"],
    )
    graph.add_conditional_edges(
        "validate_schema_node",
        route,
        ["critic_review_node", "generate_node", "research_node", "obsidian_write_node"],
    )
    graph.add_conditional_edges(
        "critic_review_node", route, ["generate_node", "research_node", "obsidian_write_node"]
    )
    graph.add_edge("obsidian_write_node", END)
    return graph.compile(checkpointer=checkpointer)
