"""The one place that locates the critic skill, whose canonical home is `.cursor/skills`."""

from __future__ import annotations

import sys
from pathlib import Path

_SKILLS_DIR = str(Path(__file__).resolve().parents[1] / ".cursor" / "skills")
if _SKILLS_DIR not in sys.path:
    sys.path.append(_SKILLS_DIR)

from critic_reviewer.critic import (  # noqa: E402
    DEFAULT_SPECULATIVE_WORDS,
    ClaudeCodeCLIBackend,
    CriticError,
    CriticReview,
    CriticReviewer,
    PydanticAIBackend,
    consume_cli_metadata,
    contains_word,
    find_speculation,
    iter_prose,
    parse_review,
    run_claude_cli,
)

__all__ = [
    "DEFAULT_SPECULATIVE_WORDS",
    "ClaudeCodeCLIBackend",
    "CriticError",
    "CriticReview",
    "CriticReviewer",
    "PydanticAIBackend",
    "consume_cli_metadata",
    "contains_word",
    "find_speculation",
    "iter_prose",
    "parse_review",
    "run_claude_cli",
]
