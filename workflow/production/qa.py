"""Post-render mechanical QA (Gate 4)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Protocol

from .spec_rules import safe_zone_sample_seconds


class RenderVerifier(Protocol):
    def verify(
        self,
        mp4_path: Path,
        *,
        manifest: dict[str, Any],
        expected_lines: list[str],
        artifact_dir: Path | None = None,
        keyframe_paths: list[str] | None = None,
    ) -> list[str]: ...


def _read_sidecar_meta(mp4_path: Path) -> dict[str, Any] | None:
    sidecar = mp4_path.with_suffix(".meta.json")
    if sidecar.is_file():
        return json.loads(sidecar.read_text(encoding="utf-8"))
    return None


def _ffprobe_streams(path: Path) -> tuple[int | None, int | None, float | None, bool]:
    if not shutil.which("ffprobe"):
        return None, None, None, False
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
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        width = height = None
        duration = None
        if streams:
            width = streams[0].get("width")
            height = streams[0].get("height")
            duration = float(streams[0].get("duration") or 0) or None
        audio_proc = subprocess.run(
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
        has_audio = "audio" in audio_proc.stdout
        return width, height, duration, has_audio
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError, ValueError):
        return None, None, None, False


def _parse_max_volume_db(ffmpeg_stderr: str) -> float | None:
    match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", ffmpeg_stderr)
    if not match:
        return None
    return float(match.group(1))


def _audio_peak_db_in_window(mp4_path: Path, *, start_sec: float = 0.45, duration_sec: float = 1.05) -> float | None:
    if not shutil.which("ffmpeg"):
        return None
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostats",
                "-ss",
                str(start_sec),
                "-t",
                str(duration_sec),
                "-i",
                str(mp4_path),
                "-af",
                "volumedetect",
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        return _parse_max_volume_db(proc.stderr)
    except (subprocess.SubprocessError, OSError):
        return None


def _normalize_line(text: str) -> str:
    return re.sub(r"\s+", "", text)


_MIN_TRANSCRIPT_CHARS = 6


def _line_covered(expected_norm: str, got_norm: str) -> bool:
    if not expected_norm or not got_norm:
        return False
    if expected_norm == got_norm:
        return True
    if len(expected_norm) < _MIN_TRANSCRIPT_CHARS:
        return expected_norm == got_norm
    if len(got_norm) < len(expected_norm) * 0.85:
        return False
    return expected_norm in got_norm


def _transcript_matches(meta_path: Path | None, expected_lines: list[str]) -> list[str]:
    if meta_path is None or not meta_path.is_file():
        return ["transcript sidecar missing for STT verification"]
    data = json.loads(meta_path.read_text(encoding="utf-8"))
    got = data.get("lines") or []
    errors: list[str] = []
    for line in expected_lines:
        norm = _normalize_line(line)
        if not any(_line_covered(norm, _normalize_line(g)) for g in got):
            errors.append(f"transcript missing expected line: {line[:80]}")
    return errors


def _verify_publish_readiness_meta(meta: dict[str, Any] | None) -> list[str]:
    """Gate 4 slop checks: mute-first 3s, sound-on opening, Instagram AI label metadata."""
    if meta is None:
        return [
            "publish metadata sidecar missing (made_with_ai / is_ai_generated / opening checks)"
        ]
    errors: list[str] = []
    if not meta.get("mute_first_3s_pass"):
        errors.append("mute_first_3s_pass false: opening must show visual movement without relying on sound")
    if not meta.get("sound_on_opening_pass"):
        errors.append(
            "sound_on_opening_pass false: sound-on delivery must not open like a polished ad read"
        )
    made = meta.get("made_with_ai")
    ai_gen = meta.get("is_ai_generated")
    if made is False:
        errors.append("made_with_ai explicitly false (contradicts publish AI label readiness)")
    if ai_gen is False:
        errors.append("is_ai_generated explicitly false (contradicts publish AI label readiness)")
    if made is not True and ai_gen is not True:
        errors.append("made_with_ai / is_ai_generated not verified for Instagram publish readiness")
    return errors


def _verify_keyframe_safe_zones(
    artifact_dir: Path | None,
    keyframe_paths: list[str] | None,
) -> list[str]:
    if not artifact_dir or not keyframe_paths:
        return ["keyframe safe-zone metadata missing (no keyframe_paths)"]
    errors: list[str] = []
    required = safe_zone_sample_seconds()
    for rel in keyframe_paths:
        path = artifact_dir / rel
        if not path.is_file():
            errors.append(f"keyframe file missing: {rel}")
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            errors.append(f"keyframe invalid JSON: {rel}")
            continue
        if not data.get("safe_zone_ok"):
            errors.append(f"keyframe safe_zone_ok false: {rel}")
        samples = data.get("safe_zone_samples") or {}
        for second in required:
            if not samples.get(second):
                errors.append(f"keyframe {rel}: safe-zone check missing/false at {second}s")
    return errors


class MechanicalRenderVerifier:
    """ffprobe/ffmpeg checks on real MP4; sidecar metadata only when no ffmpeg binary."""

    def verify(
        self,
        mp4_path: Path,
        *,
        manifest: dict[str, Any],
        expected_lines: list[str],
        artifact_dir: Path | None = None,
        keyframe_paths: list[str] | None = None,
    ) -> list[str]:
        errors: list[str] = []
        if not mp4_path.is_file() or mp4_path.stat().st_size == 0:
            return ["rendered mp4 missing or empty"]

        meta = _read_sidecar_meta(mp4_path)
        is_fake = mp4_path.read_bytes()[:4] == b"FAKE"

        width = height = duration = None
        has_audio = False
        if not is_fake:
            width, height, duration, has_audio = _ffprobe_streams(mp4_path)
        if is_fake or width is None:
            if meta:
                width = meta.get("width")
                height = meta.get("height")
                duration = meta.get("duration_sec")
                has_audio = bool(meta.get("has_audio"))

        if width != 1080 or height != 1920:
            errors.append(f"expected 1080x1920, got {width}x{height}")
        if duration is not None and (duration <= 0 or duration > 120):
            errors.append(f"duration out of bounds: {duration}s")
        if not has_audio:
            errors.append("audio stream missing")

        if manifest.get("made_with_ai_required", True):
            errors.extend(_verify_publish_readiness_meta(meta))

        if manifest.get("require_video_call_join_sfx"):
            peak = None
            if is_fake and meta:
                peak = meta.get("join_chime_peak_db")
            elif not is_fake:
                peak = _audio_peak_db_in_window(mp4_path)
            if peak is None and not is_fake:
                errors.append("0.5s video-call join SFX check failed: no energy measurement")
            elif peak is not None and peak < -40.0:
                errors.append(f"join chime too quiet at 0.45-1.5s window (peak {peak} dB)")

        transcript_path = None
        if meta and meta.get("transcript_path"):
            transcript_path = Path(str(meta["transcript_path"]))
        errors.extend(_transcript_matches(transcript_path, expected_lines))
        errors.extend(_verify_keyframe_safe_zones(artifact_dir, keyframe_paths))

        return errors


class AlwaysFailVerifier:
    def verify(
        self,
        mp4_path: Path,
        *,
        manifest: dict[str, Any],
        expected_lines: list[str],
        artifact_dir: Path | None = None,
        keyframe_paths: list[str] | None = None,
    ) -> list[str]:
        return ["forced QA failure for tests"]