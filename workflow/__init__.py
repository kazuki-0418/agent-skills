"""Generic Obsidian load -> research -> generate -> validate -> critic -> Obsidian write workflow."""

from .graph import build_graph
from .schemas import (
    TECHNICAL_ARTICLE,
    Claim,
    DomainSpec,
    DraftModel,
    Evidence,
    Finding,
    ObsidianMetadata,
    ResearchResult,
)
from .state import WorkflowState, initial_state

__all__ = [
    "TECHNICAL_ARTICLE",
    "Claim",
    "DomainSpec",
    "DraftModel",
    "Evidence",
    "Finding",
    "ObsidianMetadata",
    "ResearchResult",
    "WorkflowState",
    "build_graph",
    "initial_state",
]
