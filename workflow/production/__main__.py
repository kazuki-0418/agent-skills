"""Run the 4-gate production pipeline (offline executors unless wired otherwise)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from ..checkpointing import open_sqlite_checkpointer
from ..domains.canpitch_reel_brief import load_brief_file
from .cli_support import parse_resume_arg
from .graph import build_production_graph
from .runner import exit_code_for_state, run_production_graph
from .state import initial_production_state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m workflow.production",
        description="canpitch_reel 4-gate production LangGraph (Gate 1–4)",
    )
    parser.add_argument(
        "--draft-json",
        metavar="PATH",
        required=True,
        help="Approved CanpitchReelScriptDraft JSON (from script pipeline output)",
    )
    parser.add_argument("--brief", metavar="PATH", help="optional pre-production brief YAML/JSON")
    parser.add_argument(
        "--vault",
        default=os.environ.get("LLM_WIKI_VAULT") or None,
        help="Obsidian vault for mistakes/ learning loop (load + write failure logs)",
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
        required=True,
        help="SQLite path for LangGraph checkpoints (required for interrupt resume)",
    )
    parser.add_argument("--thread-id", help="LangGraph thread id (default: new uuid per run)")
    parser.add_argument(
        "--resume",
        metavar="JSON",
        help='resume value for interrupt(), e.g. \'true\' or \'{"approved":true}\'',
    )
    args = parser.parse_args(argv)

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

    state = initial_production_state(
        draft=draft,
        artifact_dir=args.artifact_dir,
        pre_production_brief=brief,
        spec_path=args.spec_path,
        spec_profile=args.spec_profile,
        max_credits=args.max_credits,
        per_cut_retry_limit=args.per_cut_retry_limit,
    )

    try:
        checkpointer_cm = open_sqlite_checkpointer(args.checkpoint_db)
    except (OSError, RuntimeError) as exc:
        parser.error(str(exc))

    from uuid import uuid4

    run_config: dict[str, Any] = {"configurable": {"thread_id": args.thread_id or str(uuid4())}}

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
        "vault_context",
        "history",
    )
    print(json.dumps({key: state.get(key) for key in keys}, ensure_ascii=False, indent=2))
    return exit_code_for_state(outcome=state.get("outcome"), waiting=waiting)


if __name__ == "__main__":
    sys.exit(main())