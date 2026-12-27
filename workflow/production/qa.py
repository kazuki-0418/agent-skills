"""Post-render mechanical QA (Gate 4)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Protocol


class RenderVerifier(Protocol):
    def verify(
        self,
        mp4_path: Path,
        *,
        manifest: dict[str, Any],
        expected_lines: list[str],
    ) -> list[str]: ...


def _read_sidecar_meta(mp4_path: Path) -> dict[str, Any] | None:
    sidecar = mp4_path.with_suffix(".meta.json")
    if sidecar.is_file():
        return json.loads(sidecar.read_text(encoding="utf-8"))
    return None


def _ffprobe_json(path: Path) -> dict[str, Any] | None:
    if not shutil.which("ffprobe"):
        return None
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(proc.stdout)
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return None


def _ffprobe_audio(path: Path) -> bool:
    if not shutil.which("ffprobe"):
        return False
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type",
                "-of",
                "csv=p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return "audio" in proc.stdout
    except (subprocess.SubprocessError, OSError):
        return False


def _normalize_line(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _transcript_matches(meta_path: Path | None, expected_lines: list[str]) -> list[str]:
    if meta_path is None or not meta_path.is_file():
        return ["transcript sidecar missing for STT verification"]
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    got = data.get("lines") or []
    errors: list[str] = []
    for line in expected_lines:
        norm = _normalize_line(line)
        if not any(norm in _normalize_line(g) or _normalize_line(g) in norm for g in got):
            errors.append(f"transcript missing expected line: {line[:80]}")
    return errors


class MechanicalRenderVerifier:
    """Uses ffprobe when available; falls back to ``.meta.json`` sidecars (tests)."""

    def verify(
        self,
        mp4_path: Path,
        *,
        manifest: dict[str, Any],
        expected_lines: list[str],
    ) -> list[str]:
        errors: list[str] = []
        if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
            return ["rendered mp4 missing or empty"]

        meta = _read_sidecar_meta(mp4_path)
        width = height = duration = None
        if meta:
            width = meta.get("width")
            height = meta.get("height")
            duration = meta.get("duration_sec")
        if width is None or height is None or duration is None:
            probe = _ffprobe_json(mp4_path)
            if probe:
                streams = probe.get("streams") or []
                if streams:
                    width = width or streams[0].get("width")
                    height = height or streams[0].get("height")
                    duration = duration or float(streams[0].get("duration") or 0)

        if width != 1080 or height != 1920:
            errors.append(f"expected 1080x1920, got {width}x{height}")
        if duration is not None and (duration <= 0 or duration > 120):
            errors.append(f"duration out of bounds: {duration}s")

        has_audio = bool(meta and meta.get("has_audio"))
        if not has_audio and mp4_path.stat().st_size > 0:
            has_audio = _ffprobe_audio(mp4_path)
        if not has_audio:
            errors.append("audio stream missing")

        if manifest.get("require_video_call_join_sfx"):
            peak = meta.get("join_chime_peak_db") if meta else None
            if peak is None:
                errors.append("0.5s video-call join SFX check failed: no energy measurement")
            elif peak < -40.0:
                errors.append(f"join chime too quiet at 0.45-1.5s window (peak {peak} dB)")

        transcript_path = None
        if meta and meta.get("transcript_path"):
            transcript_path = Path(str(meta["transcript_path"]))
        errors.extend(_transcript_matches(transcript_path, expected_lines))

        kf = manifest.get("cuts") or []
        if not kf:
            errors.append("manifest has no cuts for keyframe/safe-zone metadata check")
        else:
            first = kf[0]
            if not first.get("buzzy_i2v_prompt"):
                errors.append("representative cut missing I2V prompt metadata")

        return errors


class AlwaysFailVerifier:
    def verify(self, mp4_path: Path, *, manifest: dict[str, Any], expected_lines: list[str]) -> list[str]:
        return ["forced QA failure for tests"]