"""Compile the 4-gate canpitch reel production LangGraph."""

from __future__ import annotations

from functools import partial
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from .executors import ProductionExecutors
from .nodes import (
    cheap_stage_approval_node,
    cheap_stage_prep_node,
    paid_generation_node,
    post_render_qa_node,
    production_spec_gate_node,
    publish_go_approval_node,
    route_production,
)
from .qa import RenderVerifier
from .state import ProductionState


def build_production_graph(
    *,
    executors: ProductionExecutors | None = None,
    verifier: RenderVerifier | None = None,
    checkpointer: Any = None,
) -> CompiledStateGraph:
    graph = StateGraph(ProductionState)

    graph.add_node("production_spec_gate_node", production_spec_gate_node)
    graph.add_node(
        "cheap_stage_prep_node",
        partial(cheap_stage_prep_node, executors=executors),
    )
    graph.add_node("cheap_stage_approval_node", cheap_stage_approval_node)
    graph.add_node(
        "paid_generation_node",
        partial(paid_generation_node, executors=executors),
    )
    graph.add_node(
        "post_render_qa_node",
        partial(post_render_qa_node, verifier=verifier),
    )
    graph.add_node("publish_go_approval_node", publish_go_approval_node)

    graph.add_edge(START, "production_spec_gate_node")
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
                "__end__": END,
            },
        )
    return graph.compile(checkpointer=checkpointer)