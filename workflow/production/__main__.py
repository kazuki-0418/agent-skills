"""Run the 4-gate production pipeline (offline executors unless wired otherwise)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from ..checkpointing import open_sqlite_checkpointer
from ..domains.canpitch_reel_brief import load_brief_file
from .cli_support import parse_resume_arg
from .graph import build_production_graph
from .learning import consolidate_production_memory, join_metrics_with_tags
from .runner import exit_code_for_state, run_production_graph
from .state import initial_production_state


def _run_pipeline(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m workflow.production",
        description="canpitch_reel 4-gate production LangGraph (Gate 1–4)",
    )
    parser.add_argument(
        "--draft-json",
        metavar="PATH",
        help="Approved CanpitchReelScriptDraft JSON (from script pipeline output)",
    )
    parser.add_argument("--brief", metavar="PATH", help="optional pre-production brief YAML/JSON")
    parser.add_argument(
        "--vault",
        default=os.environ.get("LLM_WIKI_VAULT") or None,
        help="Obsidian vault for mistakes/ + winners/ learning loop",
    )
    parser.add_argument(
        "--artifact-dir",
        default="production_artifacts",
        help="writable directory for keyframes, clips, cache, and final mp4",
    )
    parser.add_argument(
        "--spec-path",
        help="override path to 05-reel-production-specs.md",
    )
    parser.add_argument(
        "--spec-profile",
        choices=("w53_plus", "legacy"),
        default="w53_plus",
        help="W53+ enforces 0.5s video-call join SFX in QA manifest",
    )
    parser.add_argument("--max-credits", type=float, default=500.0)
    parser.add_argument("--per-cut-retry-limit", type=int, default=2)
    parser.add_argument(
        "--checkpoint-db",
        metavar="PATH",
        help="SQLite path for LangGraph checkpoints (required for interrupt resume)",
    )
    parser.add_argument("--thread-id", help="LangGraph thread id (default: new uuid per run)")
    parser.add_argument(
        "--resume",
        metavar="JSON",
        help='resume value for interrupt(), e.g. \'true\' or \'{"approved":true}\'',
    )
    parser.add_argument(
        "--join-metrics",
        metavar="PATH",
        help="join post-publish metrics JSON with saved production_tags (requires --vault)",
    )
    parser.add_argument(
        "--consolidate",
        action="store_true",
        help="offline distill of mistakes/, winners/, and metrics joins (requires --vault)",
    )
    parser.add_argument("--run-id", help="run_id for --join-metrics when metrics file omits it")
    parser.add_argument(
        "--allow-latest-tag-fallback",
        action="store_true",
        help="with --join-metrics only: if run_id does not match, use newest production_tags file",
    )
    args = parser.parse_args(argv)

    if args.join_metrics:
        if not args.vault:
            parser.error("--join-metrics requires --vault")
        try:
            record = join_metrics_with_tags(
                Path(args.join_metrics),
                vault_root=Path(args.vault),
                run_id=args.run_id,
                allow_latest_fallback=args.allow_latest_tag_fallback,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except FileNotFoundError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(record, ensure_ascii=False, indent=2))
        return 0

    if args.consolidate:
        if not args.vault:
            parser.error("--consolidate requires --vault")
        try:
            paths = consolidate_production_memory(Path(args.vault))
        except (OSError, RuntimeError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        print(json.dumps(paths, ensure_ascii=False, indent=2))
        return 0

    if not args.draft_json:
        parser.error("--draft-json is required for production runs")
    if not args.checkpoint_db:
        parser.error("--checkpoint-db is required for production runs")

    draft_path = Path(args.draft_json)
    try:
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(f"could not read draft JSON: {exc}")

    brief: dict[str, Any] | None = None
    if args.brief:
        try:
            brief = load_brief_file(Path(args.brief))
        except (OSError, ValueError) as exc:
            parser.error(f"could not load brief: {exc}")

    from uuid import uuid4

    thread_id = args.thread_id or str(uuid4())
    state = initial_production_state(
        draft=draft,
        artifact_dir=args.artifact_dir,
        pre_production_brief=brief,
        spec_path=args.spec_path,
        spec_profile=args.spec_profile,
        max_credits=args.max_credits,
        per_cut_retry_limit=args.per_cut_retry_limit,
        thread_id=thread_id,
    )

    try:
        checkpointer_cm = open_sqlite_checkpointer(args.checkpoint_db)
    except (OSError, RuntimeError) as exc:
        parser.error(str(exc))

    run_config: dict[str, Any] = {"configurable": {"thread_id": thread_id}}

    resume_val: Any | None = None
    if args.resume is not None:
        try:
            resume_val = parse_resume_arg(args.resume)
        except ValueError as exc:
            parser.error(str(exc))

    try:
        with checkpointer_cm as checkpointer:
            graph = build_production_graph(vault=args.vault, checkpointer=checkpointer)
            state, waiting = run_production_graph(
                graph,
                fresh_state=state,
                run_config=run_config,
                resume_value=resume_val,
            )
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    keys = (
        "outcome",
        "production_manifest",
        "gate1_errors",
        "prototype_video_path",
        "rendered_mp4_path",
        "qa_errors",
        "credits_spent",
        "failures",
        "failure_log",
        "winner_log",
        "winner_logs",
        "gate2_winner_log",
        "production_tags",
        "vault_context",
        "vault_write_warnings",
        "history",
    )
    print(json.dumps({key: state.get(key) for key in keys}, ensure_ascii=False, indent=2))
    return exit_code_for_state(outcome=state.get("outcome"), waiting=waiting)


def main(argv: list[str] | None = None) -> int:
    return _run_pipeline(argv)


if __name__ == "__main__":
    sys.exit(main())