"""SHA-256 idempotency cache for paid generation calls."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def bytes_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalized_hash(payload: Mapping[str, Any]) -> str:
    """Stable SHA-256 over JSON-serializable, sorted keys."""

    def _default(obj: Any) -> str:
        if isinstance(obj, bytes):
            return bytes_sha256(obj)
        raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")

    raw = json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        default=_default,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class IdempotencyCache:
    """File-backed cache: key -> relative artifact path."""

    def __init__(self, root: Path) -> None:
        self._root = root
        self._root.mkdir(parents=True, exist_ok=True)
        self._index_path = self._root / "idempotency_index.json"
        self._index: dict[str, Any] = {}
        if self._index_path.is_file():
            self._index = json.loads(self._index_path.read_text(encoding="utf-8"))
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            return self._index.get(key)

    def put_completed(self, key: str, value: Any) -> None:
        """Persist mapping to disk before budget charge (atomic replace)."""
        with self._lock:
            self._index[key] = value
            payload = json.dumps(self._index, ensure_ascii=False, indent=2)
            tmp = self._index_path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self._index_path)
            try:
                fd = os.open(self._index_path, os.O_RDONLY)
                os.fsync(fd)
                os.close(fd)
            except OSError:
                pass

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

    def audio_cue_key(
        self,
        *,
        model: str,
        prompt: str,
        duration_sec: float,
        loop: bool,
        reference_hash: str = "",
    ) -> str:
        """Deterministic idempotency key for room-tone / standard SFX cues."""
        payload: dict[str, Any] = {
            "operation": "fal_audio_cue",
            "model": model,
            "prompt": prompt.strip(),
            "duration_sec": round(float(duration_sec), 4),
            "loop": bool(loop),
        }
        if reference_hash:
            payload["reference_hash"] = reference_hash
        return normalized_hash(payload)
