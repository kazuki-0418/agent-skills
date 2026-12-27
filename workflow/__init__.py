"""Generic Obsidian load -> research -> generate -> validate -> critic -> Obsidian write workflow."""

from .graph import build_graph
from .schemas import (
    CANPITCH_REEL_SCRIPT,
    DOMAINS,
    TECHNICAL_ARTICLE,
    CanpitchReelScriptDraft,
    Claim,
    DomainSpec,
    DraftModel,
    Evidence,
    Finding,
    ObsidianMetadata,
    ReelBeat,
    ResearchResult,
    get_domain,
)
from .state import WorkflowState, initial_state

__all__ = [
    "CANPITCH_REEL_SCRIPT",
    "DOMAINS",
    "TECHNICAL_ARTICLE",
    "CanpitchReelScriptDraft",
    "Claim",
    "DomainSpec",
    "DraftModel",
    "Evidence",
    "Finding",
    "ObsidianMetadata",
    "ReelBeat",
    "ResearchResult",
    "WorkflowState",
    "build_graph",
    "get_domain",
    "initial_state",
]
