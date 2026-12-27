"""Vault layout, file-name rules and frontmatter syntax shared by the reader and the writer."""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import yaml

WIKI, PLAYBOOKS, MISTAKES, WINNERS, AGENTS = "wiki", "playbooks", "mistakes", "winners", "AGENTS.md"
INDEX = "index.md"


class VaultError(RuntimeError):
    """The vault cannot be read or written safely."""


class UnverifiedWriteError(VaultError):
    """Something tried to put content into wiki/ that validation or the critic had not approved."""


def check_access(root: Path, folders: Iterable[str], mode: int) -> None:
    """Raise VaultError unless the vault, and those of its folders that exist, are usable.

    A folder may be missing, but it may not lead outside the vault through a symlink.
    """
    try:
        if not root.is_dir():
            raise VaultError(f"vault {root} does not exist or is not a directory")
        if not os.access(root, mode):
            raise VaultError(f"permission denied: {root}")
        for path in (root / folder for folder in folders):
            if not os.path.lexists(path):
                continue
            if not path.is_dir():
                raise VaultError(f"{path} is not a directory")
            if not path.resolve().is_relative_to(root.resolve()):
                raise VaultError(f"{path} leads outside the vault")
            if not os.access(path, mode):
                raise VaultError(f"permission denied: {path}")
    except OSError as exc:
        raise VaultError(f"cannot access vault {root}: {exc}") from exc


# --- Text -----------------------------------------------------------------


def normalize(text: str) -> str:
    """Comparison key that ignores case, full/half width, spacing and closing punctuation."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(" 。.!?")


def is_url(source: str) -> bool:
    if re.search(r"\s", source):
        return False
    try:
        parts = urlsplit(source)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def is_vault_path(source: str) -> bool:
    """A relative Markdown path inside the vault, optionally with a ``#heading``."""
    path = PurePosixPath(source.partition("#")[0])
    return (
        path.suffix == ".md"
        and not path.is_absolute()
        and ".." not in path.parts
        and not re.search(r"[\\:\n]", str(path))
    )


# --- File names -----------------------------------------------------------

_FORBIDDEN = r'/\\:*?"<>|\x00-\x1f\x7f'
# Most file systems allow 255 bytes per name. This leaves room for a suffix and ".md".
_MAX_STEM_BYTES = 200


def filename_problem(name: str) -> str | None:
    """Why ``name`` cannot be used as a note name as it stands, or None."""
    found = sorted(set(re.findall(f"[{_FORBIDDEN}]", name)))
    if found:
        return f"contains characters that file names cannot hold: {' '.join(map(repr, found))}"
    if ".." in name:
        return "contains '..'"
    if not name.strip(" .") or name.startswith("."):
        return "is empty or starts with a dot"
    return None


def safe_stem(title: str) -> str:
    """Turn any text into a file name without its extension. Never contains a path separator."""
    # Obsidian links cannot contain # ^ [ ] either.
    text = re.sub(rf"[{_FORBIDDEN}#^\[\]]+|\.\.+", " ", unicodedata.normalize("NFC", title))
    text = " ".join(text.split()).strip(" .")
    text = text.encode("utf-8", "ignore")[:_MAX_STEM_BYTES].decode("utf-8", "ignore")
    return text.strip(" .") or "note"


# --- Frontmatter ----------------------------------------------------------

_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\n(.*?)^---[ \t]*$\n?(.*)\Z", re.DOTALL | re.MULTILINE)


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Return (metadata, body). Raises ValueError when there is a header that is not a YAML mapping."""
    match = _FRONTMATTER.match(text)
    if not match:
        if re.match(r"\ufeff?---[ \t]*\n", text):
            raise ValueError("frontmatter is never closed")
        return {}, text
    try:
        meta = yaml.safe_load(match.group(1))
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid YAML: {str(exc) or type(exc).__name__}") from exc
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("frontmatter is not a mapping")
    return meta or {}, match.group(2)


def render_note(meta: Mapping[str, Any], body: str) -> str:
    header = yaml.safe_dump(dict(meta), allow_unicode=True, sort_keys=False, width=float("inf"))
    return f"---\n{header}---\n{body}"


def rendering_problem(meta: Mapping[str, Any], body: str) -> str | None:
    """Why this note would not survive being saved and read back, or None."""
    try:
        text = render_note(meta, body)
        text.encode("utf-8")
        if split_frontmatter(text) != (dict(meta), body):
            return "frontmatter does not read back as written"
    except UnicodeError:
        return "text cannot be saved as UTF-8"
    except (ValueError, yaml.YAMLError) as exc:
        return f"frontmatter: {exc}"
    return None
