"""Write to a vault: approved notes to ``wiki/``, failure logs to ``mistakes/``.

Notes are only ever created. An existing file is never replaced, except for the marked
block in ``wiki/index.md``, which is generated.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from .common import (
    INDEX,
    MISTAKES,
    WINNERS,
    WIKI,
    UnverifiedWriteError,
    VaultError,
    check_access,
    render_note,
    safe_stem,
    split_frontmatter,
)
from .reader import VaultReader

_START, _END = "<!-- llm-wiki:start -->", "<!-- llm-wiki:end -->"
_MAX_SUFFIX = 10_000


def _with_block(text: str, lines: list[str]) -> str:
    """Replace the generated block, or append one."""
    block = "\n".join([_START, *lines, _END])
    pattern = re.compile(re.escape(_START) + r".*?" + re.escape(_END), re.DOTALL)
    if pattern.search(text):
        return pattern.sub(lambda _: block, text, count=1)
    return f"{text.rstrip()}\n\n{block}\n".lstrip("\n")


def _comparable(text: str) -> tuple[dict[str, Any], str]:
    meta, body = split_frontmatter(text)
    # These differ on every run, but a note that lacks them is not the same note.
    meta |= {key: bool(meta.get(key)) for key in ("reviewed_at", "source_run_id")}
    return {key: value for key, value in meta.items() if key != "created"}, body


def _is_same_note(path: Path, text: str) -> bool:
    """Whether the file already holds this note, whatever day and run it came from."""
    try:
        return _comparable(path.read_text(encoding="utf-8")) == _comparable(text)
    except (OSError, ValueError):
        return False


def _write_new(path: Path, text: str) -> None:
    """Create the file or raise FileExistsError. A failed write leaves nothing behind."""
    with open(path, "x", encoding="utf-8", newline="\n") as file:
        try:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise


def _publish(temporary: Path, path: Path, text: str) -> bool:
    """Give the finished file its name in one step. False if the name is taken."""
    try:
        os.link(temporary, path)  # unlike os.replace, fails when the target exists
        return True
    except FileExistsError:
        return False
    except OSError:
        pass  # exFAT and some network drives have no hard links
    try:
        _write_new(path, text)
        return True
    except FileExistsError:
        return False


class VaultWriter:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser()

    def check(self) -> None:
        check_access(self.root, (WIKI, MISTAKES, WINNERS), os.W_OK | os.X_OK)

    def write_note(
        self,
        title: str,
        meta: Mapping[str, Any],
        body: str,
        *,
        schema_valid: bool,
        verdict: str | None,
        run_id: str | None = None,
    ) -> str:
        """Save an approved note as ``wiki/<title>.md`` and return its path in the vault.

        If the name is taken, a number is appended. If the same note is already there, its path
        is returned and nothing is written.

        ``critic_verdict``, ``reviewed_at`` and ``source_run_id`` are always set here and replace
        whatever ``meta`` says. Without a ``run_id`` one is generated.
        """
        if schema_valid is not True or verdict != "PASS":
            raise UnverifiedWriteError(
                f"refusing to write to {WIKI}/: schema_valid={schema_valid}, critic verdict={verdict}"
            )
        provenance = {
            "critic_verdict": verdict,
            "reviewed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source_run_id": str(run_id or "").strip() or str(uuid4()),
        }
        return self._create(WIKI, title, render_note({**meta, **provenance}, body), reuse=True)

    def log_failure(self, title: str, meta: Mapping[str, Any], body: str) -> str:
        """Save a failure log in ``mistakes/`` and return its path in the vault."""
        return self._create(MISTAKES, title, render_note(meta, body), reuse=False)

    def log_winner(self, title: str, meta: Mapping[str, Any], body: str) -> str:
        """Save a winning production recipe in ``winners/`` and return its vault path."""
        return self._create(WINNERS, title, render_note(meta, body), reuse=False)

    def _create(self, folder: str, title: str, text: str, *, reuse: bool) -> str:
        directory = self.root / folder
        check_access(self.root, (folder,), os.W_OK | os.X_OK)
        stem = safe_stem(title)
        try:
            directory.mkdir(exist_ok=True)
            temporary = directory / f".{uuid4().hex}.tmp"
            try:
                _write_new(temporary, text)
                for number in range(1, _MAX_SUFFIX):
                    path = directory / (f"{stem}.md" if number == 1 else f"{stem}-{number}.md")
                    if path.name.casefold() == INDEX:
                        continue
                    if (reuse and _is_same_note(path, text)) or _publish(temporary, path, text):
                        return path.relative_to(self.root).as_posix()
            finally:
                temporary.unlink(missing_ok=True)
        except (OSError, UnicodeError) as exc:
            raise VaultError(f"cannot write to {directory}: {exc}") from exc
        raise VaultError(f"too many notes named {stem} in {directory}")

    def update_index(self) -> None:
        """List every evidenced wiki note in ``wiki/index.md``. Text outside the markers is kept."""
        check_access(self.root, (WIKI,), os.W_OK | os.X_OK)
        lines = ["## Notes", ""]
        for note in VaultReader(self.root).notes("wiki"):
            if note.evidence:
                target = note.path.removeprefix(f"{WIKI}/").removesuffix(".md")
                topic = " ".join(note.topic.split()).replace("<!--", "&lt;!--")
                lines.append(f"- [[{target}]] {topic} ({len(note.evidence)} evidence)")
        path = self.root / WIKI / INDEX
        temporary = path.with_name(f".{uuid4().hex}.tmp")
        try:
            text = path.read_text(encoding="utf-8") if path.exists() else "# LLM Wiki\n"
            try:
                _write_new(temporary, _with_block(text, lines))
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        except (OSError, UnicodeError) as exc:
            raise VaultError(f"cannot update {WIKI}/{INDEX}: {exc}") from exc
