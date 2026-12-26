"""Obsidian vault as an LLM wiki. Plain files, no network, and no dependency on ``workflow``."""

from .common import UnverifiedWriteError, VaultError
from .reader import DEFAULT_MAX_CHARS, VaultNote, VaultReader
from .writer import VaultWriter

__all__ = [
    "DEFAULT_MAX_CHARS",
    "UnverifiedWriteError",
    "VaultError",
    "VaultNote",
    "VaultReader",
    "VaultWriter",
]
