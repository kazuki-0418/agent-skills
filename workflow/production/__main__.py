"""Run the 4-gate production pipeline (offline executors unless wired otherwise)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from langgraph.types import Command

from ..checkpointing import open_sqlite_checkpointer
from ..domains.canpitch_reel_brief import load_brief_file
from .graph import build_production_graph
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
        help="SQLite path for LangGraph checkpoints (resume with the same --thread-id)",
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

    checkpointer_cm: contextlib.AbstractContextManager[Any] = contextlib.nullcontext(None)
    if args.checkpoint_db:
        try:
            checkpointer_cm = open_sqlite_checkpointer(args.checkpoint_db)
        except (OSError, RuntimeError) as exc:
            parser.error(str(exc))

    run_config: dict[str, Any] | None = None
    if args.checkpoint_db or args.thread_id:
        from uuid import uuid4

        run_config = {"configurable": {"thread_id": args.thread_id or str(uuid4())}}

    resume_val: Any = None
    if args.resume is not None:
        try:
            resume_val = json.loads(args.resume)
        except json.JSONDecodeError:
            if args.resume.lower() in ("true", "yes", "1"):
                resume_val = True
            elif args.resume.lower() in ("false", "no", "0"):
                resume_val = False
            else:
                parser.error("--resume must be JSON or true/false")

    try:
        with checkpointer_cm as checkpointer:
            graph = build_production_graph(checkpointer=checkpointer)
            run_input: Any = state
            if run_config and checkpointer is not None:
                snapshot = graph.get_state(run_config)
                if snapshot.values:
                    state = dict(snapshot.values)
                if snapshot.next and resume_val is not None:
                    run_input = Command(resume=resume_val)
                elif snapshot.next:
                    run_input = None
                elif snapshot.values and not snapshot.next:
                    run_input = None

            if run_input is not None:
                for update in graph.stream(run_input, stream_mode="updates", config=run_config or None):
                    for node, change in update.items():
                        if "history" in change and change["history"]:
                            print(f"[{node}] {change['history'][-1]['detail']}", file=sys.stderr)
                        state.update(change)
            if run_config and checkpointer is not None:
                final = graph.get_state(run_config)
                if final.values:
                    state = dict(final.values)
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
        "history",
    )
    print(json.dumps({key: state.get(key) for key in keys}, ensure_ascii=False, indent=2))
    outcome = state.get("outcome")
    snap_interrupt = isinstance(state, dict) and "__interrupt__" in state
    if snap_interrupt:
        return 0
    return 0 if outcome == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())