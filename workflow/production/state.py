"""State for the canpitch reel production LangGraph (4 gates)."""

from __future__ import annotations

import operator
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict
from uuid import uuid4

from ..state import ContextNote

ProductionOutcome = Literal[
    "PASS",
    "REJECTED_SPEC",
    "QA_FAILED",
    "BUDGET_EXCEEDED",
    "PRICING_UNAVAILABLE",
    "MAX_RETRIES",
    "AWAITING_CHEAP_APPROVAL",
    "AWAITING_PUBLISH_GO",
]

ProductionRoute = Literal[
    "production_spec_gate_node",
    "cheap_stage_prep_node",
    "cheap_stage_approval_node",
    "paid_generation_node",
    "post_render_qa_node",
    "publish_go_approval_node",
    "end",
]


class ProductionHistoryEvent(TypedDict, total=False):
    node: str
    detail: str


class ProductionFailure(TypedDict):
    """Recorded in mistakes/ when a production run fails or is rejected."""

    status: str
    node: str
    reason: str
    missing: list[str]


class ProductionState(TypedDict, total=False):
    # Inputs (from script pipeline or CLI JSON)
    draft: dict[str, Any]
    pre_production_brief: dict[str, Any] | None
    artifact_dir: str
    spec_path: str | None
    spec_profile: Literal["w53_plus", "legacy"]
    run_id: str
    thread_id: str | None
    topic: str
    task: str

    # Vault learning loop (same mistakes/ folder as the script pipeline)
    vault_context: list[ContextNote]
    failures: Annotated[list[ProductionFailure], operator.add]
    failure_log: str | None
    vault_error: str | None
    vault_write_warnings: list[str]

    # Positive episodic memory (winners/)
    winner_log: str | None
    winner_logs: list[str]
    gate2_winner_log: str | None
    production_tags: dict[str, Any] | None
    visual_breakdown: dict[str, Any] | None

    # Gate 1
    production_manifest: dict[str, Any] | None
    gate1_errors: list[str]

    # Cheap stage artifacts (paths relative to artifact_dir)
    keyframe_paths: list[str]
    prototype_cut_index: int
    prototype_video_path: str | None

    # Human gates
    cheap_stage_approved: bool | None
    publish_go: bool | None

    # Paid generation outputs
    cut_video_paths: list[str]
    voice_audio_path: str | None
    rendered_mp4_path: str | None
    credits_spent: float

    # Gate 4 QA
    qa_errors: list[str]
    qa_passed: bool

    # Budget / retries
    max_credits: float
    max_run_budget_usd: float
    gate3_use_live_pricing: bool
    gate3_require_live_pricing: bool
    per_cut_retry_limit: int
    paid_retry_counts: dict[str, int]

    # Control
    next_node: ProductionRoute
    outcome: ProductionOutcome | None
    history: Annotated[list[ProductionHistoryEvent], operator.add]


def initial_production_state(
    *,
    draft: dict[str, Any],
    artifact_dir: str | Path,
    pre_production_brief: dict[str, Any] | None = None,
    spec_path: str | None = None,
    spec_profile: Literal["w53_plus", "legacy"] = "w53_plus",
    max_credits: float = 500.0,
    max_run_budget_usd: float = 5.0,
    gate3_use_live_pricing: bool = False,
    gate3_require_live_pricing: bool = False,
    per_cut_retry_limit: int = 3,
    run_id: str | None = None,
    thread_id: str | None = None,
) -> ProductionState:
    if not draft:
        raise ValueError("draft is required for production")
    root = Path(artifact_dir)
    title = str(draft.get("title") or "canpitch reel production")
    return ProductionState(
        draft=draft,
        pre_production_brief=pre_production_brief,
        artifact_dir=str(root),
        spec_path=spec_path,
        spec_profile=spec_profile,
        run_id=(run_id or "").strip() or str(uuid4()),
        thread_id=thread_id,
        topic=title,
        task="canpitch_reel production",
        vault_context=[],
        failures=[],
        failure_log=None,
        vault_error=None,
        vault_write_warnings=[],
        winner_log=None,
        winner_logs=[],
        gate2_winner_log=None,
        production_tags=None,
        visual_breakdown=None,
        production_manifest=None,
        gate1_errors=[],
        keyframe_paths=[],
        prototype_cut_index=0,
        prototype_video_path=None,
        cheap_stage_approved=None,
        publish_go=None,
        cut_video_paths=[],
        voice_audio_path=None,
        rendered_mp4_path=None,
        credits_spent=0.0,
        qa_errors=[],
        qa_passed=False,
        max_credits=max_credits,
        max_run_budget_usd=max_run_budget_usd,
        gate3_use_live_pricing=gate3_use_live_pricing,
        gate3_require_live_pricing=gate3_require_live_pricing,
        per_cut_retry_limit=per_cut_retry_limit,
        paid_retry_counts={},
        next_node="production_spec_gate_node",
        outcome=None,
        history=[],
    )