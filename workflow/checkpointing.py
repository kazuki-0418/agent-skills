"""Optional LangGraph SQLite checkpoint helper for the CLI."""

from __future__ import annotations

import sqlite3
from typing import Any


def open_sqlite_checkpointer(db_path: str) -> Any:
    """Open a synchronous SQLite checkpointer at ``db_path``."""
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
    except ImportError as exc:  # pragma: no cover - missing optional extra
        raise RuntimeError(
            "SQLite checkpoints require the langgraph-checkpoint-sqlite package "
            "(install project dependencies from pyproject.toml)."
        ) from exc
    conn = sqlite3.connect(db_path, check_same_thread=False)
    saver = SqliteSaver(conn)
    saver.setup()
    return saver