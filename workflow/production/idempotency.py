"""SHA-256 idempotency cache for paid generation calls."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def normalized_hash(payload: Mapping[str, Any]) -> str:
    """Stable SHA-256 over JSON-serializable, sorted keys."""
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class IdempotencyCache:
    """File-backed cache: key -> result path or opaque result dict."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        self._index_path = self._root / "idempotency_index.json"
        self._index: dict[str, Any] = {}
        if self._index_path.is_file():
            self._index = json.loads(self._index_path.read_text(encoding="utf-8"))

    def get(self, key: str) -> Any | None:
        return self._index.get(key)

    def put(self, key: str, value: Any) -> None:
        self._index[key] = value
        self._index_path.write_text(json.dumps(self._index, ensure_ascii=False, indent=2), encoding="utf-8")

    def paid_key(self, *, operation: str, model: str, prompt: str, reference_hash: str, params: dict[str, Any]) -> str:
        return normalized_hash(
            {
                "operation": operation,
                "model": model,
                "prompt": prompt.strip(),
                "reference_hash": reference_hash,
                "params": params,
            }
        )