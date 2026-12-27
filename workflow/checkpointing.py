"""Optional LangGraph SQLite checkpoint helper for the CLI."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


@contextmanager
def open_sqlite_checkpointer(db_path: str) -> Iterator[Any]:
    """Open a synchronous SQLite checkpointer at ``db_path`` and close it on exit."""
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver
    except ImportError as exc:  # pragma: no cover - missing optional extra
        raise RuntimeError(
            "SQLite checkpoints require the langgraph-checkpoint-sqlite package "
            "(install project dependencies from pyproject.toml)."
        ) from exc
    with SqliteSaver.from_conn_string(db_path) as saver:
        saver.setup()
        yield saver