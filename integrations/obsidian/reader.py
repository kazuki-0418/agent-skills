"""Read and search a vault: ``wiki/``, ``playbooks/``, ``mistakes/`` and ``AGENTS.md``.

One bad note never stops a run: it is skipped or read as raw text. Only a vault that
cannot be used at all raises, and always as ``VaultError``.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from .common import AGENTS, INDEX, MISTAKES, PLAYBOOKS, WIKI, check_access, normalize, split_frontmatter

logger = logging.getLogger(__name__)

Kind = Literal["wiki", "agents", "playbooks", "mistakes"]
_FOLDERS: dict[Kind, str] = {"wiki": WIKI, "playbooks": PLAYBOOKS, "mistakes": MISTAKES}

# Characters, not tokens: roughly 6,000 tokens of English, or up to 24,000 of Japanese.
DEFAULT_MAX_CHARS = 24_000
MAX_FILE_CHARS = 1_000_000
_TRIMMED = "\n…[trimmed]"
# Share of the search terms a note must contain to count as related.
_MIN_RELEVANCE = 0.5
_CANPITCH_REEL_SCRIPT_TAG = "canpitch-reel-script"


def _note_tags(note: VaultNote) -> set[str]:
    return {normalize(tag) for tag in _scalar_texts(note.meta.get("tags"))}


def _is_canpitch_reel_script(note: VaultNote) -> bool:
    return normalize(_CANPITCH_REEL_SCRIPT_TAG) in _note_tags(note)


@dataclass(frozen=True)
class VaultNote:
    path: str  # relative to the vault, with "/" separators
    kind: Kind
    topic: str
    aliases: list[str]
    evidence: list[Any]  # as stored, possibly hand-edited: validate before use
    meta: dict[str, Any]
    body: str

    @property
    def links(self) -> list[str]:
        """Targets of the [[wikilinks]] in the body."""
        return [target.strip() for target in re.findall(r"\[\[([^\]|#]+)", self.body)]

    def covers(self, topic: str) -> bool:
        """Exact match, ignoring case, width and spacing.

        A loose match could reuse evidence about something else.
        """
        return normalize(topic) in map(normalize, (self.topic, *self.aliases))


def _scalar_texts(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [str(item) for item in items if isinstance(item, (str, int, float, date)) and str(item).strip()]


def _dates_to_text(item: Any) -> Any:
    """YAML turns an unquoted 2026-12-01 into a date; evidence stores text."""
    if not isinstance(item, dict):
        return item
    return {k: v.isoformat() if isinstance(v, (date, datetime)) else v for k, v in item.items()}


def _terms(text: str) -> set[str]:
    """Search terms: ASCII words, and character pairs for scripts written without spaces."""
    terms = set()
    for run in re.findall(r"[a-z0-9]+|[^\W\x00-\x7f]+", normalize(text)):
        if run.isascii():
            terms |= {run} if len(run) > 2 else set()
        else:
            terms |= {run[i : i + 2] for i in range(max(len(run) - 1, 1))}
    return terms


def _relevance(note: VaultNote, queries: Sequence[str]) -> float:
    if any(note.covers(query) for query in queries):
        return 1.0
    text = normalize(f"{note.path} {note.topic} {note.body}")
    shares = [sum(term in text for term in terms) / len(terms) for terms in map(_terms, queries) if terms]
    return max(shares, default=0.0)


def _trim(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_TRIMMED):
        return text[:limit]
    return text[: limit - len(_TRIMMED)] + _TRIMMED


def _parse_note_timestamp(value: Any) -> float | None:
    """Sort key from frontmatter ``reviewed_at`` or ``created``."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        else:
            value = value.astimezone(timezone.utc)
        return value.timestamp()
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc).timestamp()
    if isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
            return parsed.timestamp()
        except ValueError:
            pass
        for fmt in ("%Y-%m-%d", "%Y/%m/%d"):
            try:
                return datetime.strptime(text[:10], fmt).replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                continue
    return None


def _note_frontmatter_timestamp(note: VaultNote) -> float | None:
    for key in ("reviewed_at", "created"):
        if stamp := _parse_note_timestamp(note.meta.get(key)):
            return stamp
    return None


def _failure_log_tags(note: VaultNote) -> set[str]:
    return {normalize(tag) for tag in _scalar_texts(note.meta.get("tags"))}


def _is_runtime_failure_log(note: VaultNote) -> bool:
    """Runtime failure logs from ``VaultWriter.log_failure`` / ``compose_failure``."""
    if note.kind != "mistakes":
        return False
    if note.meta.get("pinned") is True:
        return False
    if note.path.startswith(f"{MISTAKES}/logs/"):
        return True
    note_type = note.meta.get("type")
    if note_type == "failure_log":
        return True
    if isinstance(note_type, str) and note_type and note_type != "failure_log":
        return False
    # Legacy compose_failure logs: llm-wiki + mistake tags and a failures list.
    tags = _failure_log_tags(note)
    if normalize("llm-wiki") in tags and normalize("mistake") in tags and isinstance(
        note.meta.get("failures"), list
    ):
        return True
    return False


class VaultReader:
    def __init__(self, root: str | Path, max_chars: int = DEFAULT_MAX_CHARS) -> None:
        if max_chars < 1:
            raise ValueError("max_chars must be positive")
        self.root = Path(root).expanduser()
        self.max_chars = max_chars

    def check(self) -> None:
        check_access(self.root, _FOLDERS.values(), os.R_OK | os.X_OK)

    # --- Notes ---

    def _paths(self, kind: Kind) -> Iterator[Path]:
        if kind == "agents":
            paths = [self.root / AGENTS]
        else:
            paths = []
            for folder, subfolders, names in os.walk(
                self.root / _FOLDERS[kind], onerror=lambda exc: logger.info("skipped folder: %s", exc)
            ):
                subfolders[:] = [name for name in subfolders if not name.startswith(".")]  # .obsidian, .trash
                paths += [Path(folder, n) for n in names if n.endswith(".md") and not n.startswith(".")]
        index = self.root / WIKI / INDEX
        real_root = self.root.resolve()
        for path in sorted(paths):
            if path != index and path.is_file() and path.resolve().is_relative_to(real_root):
                yield path

    def _read(self, path: Path, kind: Kind) -> VaultNote | None:
        relative = path.relative_to(self.root).as_posix()
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                text = file.read(MAX_FILE_CHARS)
        except OSError as exc:
            logger.warning("skipped unreadable note %s: %s", relative, exc)
            return None
        if not text.strip():
            return None
        try:
            meta, body = split_frontmatter(text)
        except ValueError as exc:
            logger.warning("reading %s as raw text: %s", relative, exc)
            meta, body = {}, text
        evidence = meta.get("evidence")
        return VaultNote(
            path=relative,
            kind=kind,
            topic=next(iter(_scalar_texts(meta.get("topic"))), path.stem),
            aliases=_scalar_texts(meta.get("aliases")),
            evidence=[_dates_to_text(item) for item in evidence] if isinstance(evidence, list) else [],
            meta=meta,
            body=body,
        )

    def notes(self, kind: Kind) -> list[VaultNote]:
        return [note for path in self._paths(kind) if (note := self._read(path, kind))]

    def find(self, topic: str) -> list[VaultNote]:
        """Wiki notes about exactly this topic."""
        return [note for note in self.notes("wiki") if note.covers(topic)]

    def recent_wiki_notes(self, limit: int = 3, *, reel_scripts_only: bool = False) -> list[VaultNote]:
        """Up to ``limit`` newest ``wiki/`` notes, excluding ``wiki/index.md``.

        Sort by frontmatter ``reviewed_at`` or ``created`` (descending), falling back to file mtime.
        When ``reel_scripts_only``, keep only notes tagged ``canpitch-reel-script`` (workflow saves).
        """
        if limit < 1:
            return []
        index = (self.root / WIKI / INDEX).resolve()
        dated: list[tuple[tuple[float, float, str], VaultNote]] = []
        for path in self._paths("wiki"):
            try:
                if path.resolve() == index:
                    continue
            except OSError:
                continue
            if note := self._read(path, "wiki"):
                if reel_scripts_only and not _is_canpitch_reel_script(note):
                    continue
                try:
                    mtime = path.stat().st_mtime
                except OSError as exc:
                    logger.warning("skipped wiki note %s: %s", note.path, exc)
                    continue
                fm = _note_frontmatter_timestamp(note)
                sort_key = (fm if fm is not None else mtime, mtime, note.path)
                dated.append((sort_key, note))
        dated.sort(key=lambda item: item[0], reverse=True)
        return [note for _, note in dated[:limit]]

    def has_source(self, source: str, *, topic: str) -> bool:
        """Whether a vault path can back a claim: a real file that is neither the topic's own note,
        the index, nor a failure log."""
        try:
            root = self.root.resolve()
            target = (self.root / source.partition("#")[0]).resolve()
            if not target.is_file() or not target.is_relative_to(root):
                return False
            mistakes = (root / MISTAKES).resolve()  # may itself be a symlink
        except (OSError, ValueError):
            return False
        own = {(self.root / path).resolve() for path in (f"{WIKI}/{INDEX}", *(n.path for n in self.find(topic)))}
        return target not in own and not target.is_relative_to(mistakes)

    # --- Context ---

    def load_context(
        self,
        topic: str,
        queries: Sequence[str] = (),
        *,
        recent_wiki_count: int = 0,
    ) -> list[dict[str, str]]:
        """Background for the agents, whose contents add up to at most ``max_chars``.

        Priority: the topic's wiki notes, AGENTS.md, playbooks, related mistakes, related wiki
        notes. One note may use a third of the budget, so a huge one cannot crowd out the rest.
        When ``recent_wiki_count`` > 0, up to that many newest saved reel scripts (``canpitch-reel-script``
        tag, excluding index) are loaded after pinned/topic mistakes and before runtime failure logs,
        each with ``recent_reel_script_rank`` (1 = newest), so repetition checks are never starved by
        ``mistakes/`` runtime logs.
        """
        searches = [topic, *queries]
        ranked: list[tuple[tuple, VaultNote]] = []
        runtime_mistakes: list[VaultNote] = []
        for kind in ("wiki", "agents", "playbooks", "mistakes"):
            for note in self.notes(kind):
                score = _relevance(note, searches)
                if kind == "wiki" and score < _MIN_RELEVANCE:
                    continue
                own = kind == "wiki" and note.covers(topic)
                priority = 0 if own else {"agents": 1, "playbooks": 2, "mistakes": 3, "wiki": 4}[kind]
                if kind == "mistakes" and _is_runtime_failure_log(note):
                    runtime_mistakes.append(note)
                    continue
                # Mistakes are guardrails: never rank them below each other by topic relevance.
                order = (priority, note.path) if kind == "mistakes" else (priority, -score, note.path)
                ranked.append((order, note))
        ranked.sort(key=lambda item: item[0])
        root = self.root

        def _runtime_sort_key(note: VaultNote) -> tuple[float, float, str]:
            path = root / note.path
            mtime = 0.0
            try:
                mtime = path.stat().st_mtime
            except OSError:
                pass
            fm = _note_frontmatter_timestamp(note)
            return (fm if fm is not None else mtime, mtime, note.path)

        runtime_ranked = sorted(runtime_mistakes, key=_runtime_sort_key, reverse=True)

        recent_notes: list[VaultNote] = []
        if recent_wiki_count > 0:
            recent_notes = self.recent_wiki_notes(recent_wiki_count, reel_scripts_only=True)
        recent_ranks = {note.path: str(rank) for rank, note in enumerate(recent_notes, start=1)}

        context, remaining = [], self.max_chars
        per_note_cap = max(self.max_chars // 3, 1)
        for _, note in ranked:
            # Permanent guardrails and topic-related notes (runtime logs are handled last).
            limit = min(remaining, per_note_cap)
            content = _trim(note.body.strip(), limit)
            if content:
                context.append({"path": note.path, "kind": note.kind, "content": content})
                remaining -= len(content)

        if recent_ranks:
            for item in context:
                if rank := recent_ranks.get(item["path"]):
                    item["recent_reel_script_rank"] = rank
            seen = {item["path"] for item in context}
            for note in recent_notes:
                if note.path in seen or remaining <= 0:
                    continue
                limit = min(remaining, per_note_cap)
                content = _trim(note.body.strip(), limit)
                if content:
                    context.append(
                        {
                            "path": note.path,
                            "kind": note.kind,
                            "content": content,
                            "recent_reel_script_rank": recent_ranks[note.path],
                        }
                    )
                    remaining -= len(content)
                    seen.add(note.path)

        runtime_left = len(runtime_ranked)
        for note in runtime_ranked:
            if remaining <= 0:
                break
            # Split only the remaining budget across runtime failure logs (newest first).
            limit = min(remaining, per_note_cap, max(remaining // runtime_left, 1))
            runtime_left -= 1
            content = _trim(note.body.strip(), limit)
            if content:
                context.append({"path": note.path, "kind": note.kind, "content": content})
                remaining -= len(content)
        return context
