"""Workflow state. Plain JSON-compatible values, so any LangGraph checkpointer can store it."""

from __future__ import annotations

import operator
from collections.abc import Sequence
from typing import Annotated, Any, Literal, TypedDict
from uuid import uuid4

DEFAULT_MAX_RETRIES = 3

Route = Literal[
    "research_node", "generate_node", "validate_schema_node", "critic_review_node", "obsidian_write_node", "end"
]
Outcome = Literal["PASS", "ESCALATE_HUMAN", "MAX_RETRIES"]


class WikiResult(TypedDict):
    """What the wiki held when the run started."""

    status: Literal["hit", "partial", "miss"]
    notes: list[str]  # vault paths of the matching notes
    covered: list[str]
    gaps: list[str]


class ContextNote(TypedDict):
    """A trimmed vault note. Untrusted: whoever can edit the vault wrote it."""

    path: str
    kind: str
    content: str


class Failure(TypedDict):
    """Something to record in mistakes/ when the run ends."""

    status: Literal["RETRY_RESEARCH", "ESCALATE_HUMAN", "MAX_RETRIES"]
    node: str
    reason: str
    missing: list[str]


class HistoryEvent(TypedDict, total=False):
    node: str
    next: Route
    retry_count: int
    detail: str
    usage: Any
    total_cost_usd: float
    duration_ms: int


class WorkflowState(TypedDict, total=False):
    # Input
    task: str
    requirements: list[str]
    pre_production_brief: dict[str, Any] | None  # structured お題ファイル when the domain defines brief_model
    max_retries: int  # how many send-backs are allowed after the first attempt

    run_id: str  # recorded as source_run_id in the wiki note; the same for the whole run
    topic: str  # which wiki notes to reuse
    research_questions: list[str]  # what needs evidence

    # Knowledge
    wiki_result: WikiResult | None
    vault_context: list[ContextNote]  # background only, never evidence
    vault_error: str  # set when the vault is unusable
    research_gaps: list[str]  # what research must answer next; what it could not answer afterwards
    research_skipped: bool  # True while the wiki alone has been enough
    # Every accepted Finding, from the wiki or research. Reaches wiki/ only after PASS.
    evidence: list[dict[str, Any]]

    # Artifacts
    research_context: str  # the researcher's notes
    draft: Any  # untrusted until validate_schema_node accepts it
    schema_valid: bool  # about the current draft
    validation_errors: list[str]
    critic_review: dict[str, Any] | None  # latest CriticReview; kept so a retry can act on it

    # Control
    retry_count: int  # +1 on every send-back, whichever node it goes to
    next_node: Route
    needs_human_review: bool
    human_review_reason: str
    history: Annotated[list[HistoryEvent], operator.add]

    # Result
    outcome: Outcome | None
    failures: Annotated[list[Failure], operator.add]
    saved_note: str | None  # vault path in wiki/
    failure_log: str | None  # vault path in mistakes/


def ensure_run_id(run_id: str | None) -> str:
    return (run_id or "").strip() or str(uuid4())


def initial_state(
    task: str,
    requirements: Sequence[str] = (),
    *,
    topic: str | None = None,
    research_questions: Sequence[str] | None = None,
    pre_production_brief: dict[str, Any] | None = None,
    max_retries: int = DEFAULT_MAX_RETRIES,
    run_id: str | None = None,
) -> WorkflowState:
    """Build the input state.

    ``topic`` defaults to the task. ``research_questions`` defaults to the
    requirements, or to the task when there are none. Pass it when some
    requirements are style rules, which no research can answer. ``run_id`` is generated
    when omitted.
    """
    if not task.strip():
        raise ValueError("task must not be empty")
    if isinstance(requirements, str) or isinstance(research_questions, str):
        raise TypeError("requirements and research_questions must be sequences of strings, not one string")
    questions = list(research_questions or requirements or [task])
    if not all(question.strip() for question in questions):
        raise ValueError("requirements and research_questions must not contain blank items")
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    return WorkflowState(
        task=task,
        requirements=list(requirements),
        pre_production_brief=pre_production_brief,
        max_retries=max_retries,
        run_id=ensure_run_id(run_id),
        topic=(topic or "").strip() or task.strip(),
        research_questions=questions,
        wiki_result=None,
        vault_context=[],
        vault_error="",
        research_gaps=[],
        research_skipped=False,
        evidence=[],
        research_context="",
        draft=None,
        schema_valid=False,
        validation_errors=[],
        critic_review=None,
        retry_count=0,
        needs_human_review=False,
        human_review_reason="",
        history=[],
        outcome=None,
        failures=[],
        saved_note=None,
        failure_log=None,
    )
