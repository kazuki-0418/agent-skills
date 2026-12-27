"""Run one domain: ``python -m workflow "task" -r "requirement"``. Calls the Claude CLI."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from . import DOMAINS, build_graph, get_domain, initial_state
from .domains.canpitch_reel_brief import load_brief_file
from ._critic import ClaudeCodeCLIBackend, CriticError, CriticReviewer
from .checkpointing import open_sqlite_checkpointer
from .defaults import ClaudeCodeGenerator, ClaudeCodeResearcher
from .nodes import ResearchError
from .state import DEFAULT_MAX_RETRIES, WorkflowState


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
    parser.add_argument("--researcher-model", help="Claude model for the researcher CLI")
    parser.add_argument("--generator-model", help="Claude model for the generator CLI")
    parser.add_argument("--critic-model", help="Claude model for the critic CLI")
    parser.add_argument(
        "--checkpoint-db",
        metavar="PATH",
        help="SQLite path for LangGraph checkpoints (resume with the same --thread-id)",
    )
    parser.add_argument(
        "--thread-id",
        help="LangGraph thread id for checkpointing (default: a new uuid per run)",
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
    build_kwargs: dict[str, Any] = {"vault": args.vault, "domain": domain}
    if args.researcher_model:
        build_kwargs["researcher"] = ClaudeCodeResearcher(model=args.researcher_model)
    if args.generator_model:
        build_kwargs["generator"] = ClaudeCodeGenerator(model=args.generator_model)
    if args.critic_model:
        build_kwargs["critic"] = CriticReviewer(
            backend=ClaudeCodeCLIBackend(model=args.critic_model),
            speculative_words=domain.draft_model.speculative_words,
        )
    if args.checkpoint_db:
        try:
            build_kwargs["checkpointer"] = open_sqlite_checkpointer(args.checkpoint_db)
        except (OSError, RuntimeError) as exc:
            parser.error(str(exc))
    run_config: dict[str, Any] | None = None
    if args.checkpoint_db or args.thread_id:
        from uuid import uuid4

        run_config = {"configurable": {"thread_id": args.thread_id or str(uuid4())}}
    try:
        graph = build_graph(**build_kwargs)
        run_input: WorkflowState | None = state
        if run_config and build_kwargs.get("checkpointer"):
            snapshot = graph.get_state(run_config)
            if snapshot.values and snapshot.next:
                run_input = None
                state = dict(snapshot.values)
        for update in graph.stream(run_input, stream_mode="updates", config=run_config or None):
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
