"""Run one domain: ``python -m workflow "task" -r "requirement"``. Calls the Claude CLI."""

from __future__ import annotations

import argparse
import json
import os
import sys

from pathlib import Path

from . import DOMAINS, build_graph, get_domain, initial_state
from .domains.canpitch_reel_brief import load_brief_file
from ._critic import CriticError
from .nodes import ResearchError
from .state import DEFAULT_MAX_RETRIES


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m workflow", description=__doc__)
    parser.add_argument("task")
    parser.add_argument("-r", "--requirement", action="append", default=[], help="repeatable")
    parser.add_argument(
        "-q", "--question", action="append", help="what needs evidence; repeatable (default: the requirements)"
    )
    parser.add_argument(
        "--domain",
        choices=sorted(DOMAINS),
        default="technical_article",
        help="what to write (default: %(default)s)",
    )
    parser.add_argument("--topic", help="wiki topic to reuse (default: the task)")
    parser.add_argument(
        "--vault",
        default=os.environ.get("LLM_WIKI_VAULT") or "vault",
        help="existing Obsidian vault directory (default: $LLM_WIKI_VAULT or ./vault)",
    )
    parser.add_argument("--max-retries", type=int, default=DEFAULT_MAX_RETRIES)
    parser.add_argument(
        "--brief",
        metavar="PATH",
        help="structured pre-production brief (YAML/JSON or markdown with YAML frontmatter)",
    )
    args = parser.parse_args(argv)
    domain = get_domain(args.domain)
    brief: dict | None = None
    if args.brief:
        if domain.brief_model is None:
            parser.error(f"--brief is not used for domain {args.domain!r}")
        try:
            brief = load_brief_file(Path(args.brief))
        except (OSError, ValueError) as exc:
            parser.error(f"could not load brief: {exc}")
    elif domain.brief_model is not None:
        parser.error(f"--brief is required for domain {args.domain!r}")
    try:
        state = initial_state(
            args.task,
            args.requirement,
            topic=args.topic,
            research_questions=args.question,
            pre_production_brief=brief,
            max_retries=args.max_retries,
        )
    except ValueError as exc:
        parser.error(str(exc))
    try:
        for update in build_graph(vault=args.vault, domain=domain).stream(state, stream_mode="updates"):
            for node, change in update.items():
                state.update(change)
                print(f"[{node}] {change['history'][-1]['detail']}", file=sys.stderr)
    except (CriticError, ResearchError) as exc:  # Claude CLI failures in research and generation
        print(f"error: {exc}", file=sys.stderr)
        return 2
    keys = (
        "outcome",
        "saved_note",
        "failure_log",
        "vault_error",
        "draft",
        "critic_review",
        "wiki_result",
        "research_skipped",
        "retry_count",
        "needs_human_review",
        "human_review_reason",
    )
    print(json.dumps({key: state.get(key) for key in keys}, ensure_ascii=False, indent=2))
    return 1 if state["needs_human_review"] else 0


if __name__ == "__main__":
    sys.exit(main())
