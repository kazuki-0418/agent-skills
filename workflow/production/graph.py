"""Compile the 4-gate canpitch reel production LangGraph."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from integrations.obsidian import DEFAULT_MAX_CHARS, VaultReader, VaultWriter

from .executors import ProductionExecutors
from .providers.fal_adapter import FalQueueAdapter
from .nodes import (
    cheap_stage_approval_node,
    cheap_stage_prep_node,
    paid_generation_node,
    post_render_qa_node,
    production_obsidian_write_node,
    production_spec_gate_node,
    production_vault_load_node,
    publish_go_approval_node,
    route_from_vault_load,
    route_production,
)
from .qa import RenderVerifier
from .state import ProductionState


def build_production_graph(
    *,
    executors: ProductionExecutors | None = None,
    verifier: RenderVerifier | None = None,
    fal_adapter: FalQueueAdapter | None = None,
    vault: str | Path | None = None,
    context_chars: int = DEFAULT_MAX_CHARS,
    checkpointer: Any = None,
) -> CompiledStateGraph:
    reader = None if vault is None else VaultReader(vault, max_chars=context_chars)
    writer = None if vault is None else VaultWriter(vault)

    graph = StateGraph(ProductionState)

    graph.add_node(
        "production_vault_load_node",
        partial(production_vault_load_node, reader=reader, writer=writer),
    )
    graph.add_node("production_spec_gate_node", production_spec_gate_node)
    graph.add_node(
        "cheap_stage_prep_node",
        partial(cheap_stage_prep_node, executors=executors),
    )
    graph.add_node("cheap_stage_approval_node", cheap_stage_approval_node)
    graph.add_node(
        "paid_generation_node",
        partial(paid_generation_node, executors=executors, fal_adapter=fal_adapter),
    )
    graph.add_node(
        "post_render_qa_node",
        partial(post_render_qa_node, verifier=verifier),
    )
    graph.add_node("publish_go_approval_node", publish_go_approval_node)
    graph.add_node(
        "production_obsidian_write_node",
        partial(production_obsidian_write_node, writer=writer),
    )

    graph.add_edge(START, "production_vault_load_node")
    graph.add_conditional_edges(
        "production_vault_load_node",
        route_from_vault_load,
        {"production_spec_gate_node": "production_spec_gate_node"},
    )
    for node in (
        "production_spec_gate_node",
        "cheap_stage_prep_node",
        "cheap_stage_approval_node",
        "paid_generation_node",
        "post_render_qa_node",
        "publish_go_approval_node",
    ):
        graph.add_conditional_edges(
            node,
            route_production,
            {
                "cheap_stage_prep_node": "cheap_stage_prep_node",
                "cheap_stage_approval_node": "cheap_stage_approval_node",
                "paid_generation_node": "paid_generation_node",
                "post_render_qa_node": "post_render_qa_node",
                "publish_go_approval_node": "publish_go_approval_node",
                "production_obsidian_write_node": "production_obsidian_write_node",
            },
        )
    graph.add_edge("production_obsidian_write_node", END)
    return graph.compile(checkpointer=checkpointer)