"""Post-render mechanical QA (Gate 4)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Protocol

from .editing_specs import EditSpec
from .spec_rules import safe_zone_sample_seconds

TARGET_INTEGRATED_LUFS = -14.0
LUFS_TOLERANCE = 2.0
JOIN_SFX_TARGET_SEC = 0.5
JOIN_SFX_WINDOW_SEC = 0.35
DEFAULT_MAX_SILENCE_SEC = 1.0
DEFAULT_SILENCE_THRESHOLD_DB = -50.0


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


def parse_ffmpeg_silencedetect(
    stderr: str,
    *,
    threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB,
    file_duration_sec: float | None = None,
) -> list[tuple[float, float, float]]:
    """Parse ffmpeg silencedetect lines into ``(start_sec, end_sec, duration_sec)`` tuples."""
    del threshold_db  # threshold is set on the ffmpeg filter; parser is stderr-only.
    intervals: list[tuple[float, float, float]] = []
    starts: dict[int, float] = {}
    for line in stderr.splitlines():
        start_match = re.search(r"silence_start:\s*(-?\d+(?:\.\d+)?)", line)
        if start_match:
            idx = len(starts)
            starts[idx] = float(start_match.group(1))
            continue
        end_match = re.search(
            r"silence_end:\s*(-?\d+(?:\.\d+)?)\s*\|\s*silence_duration:\s*(-?\d+(?:\.\d+)?)",
            line,
        )
        if end_match and starts:
            end_sec = float(end_match.group(1))
            duration = float(end_match.group(2))
            start_sec = starts.pop(max(starts))
            intervals.append((start_sec, end_sec, duration))
    if starts and file_duration_sec is not None:
        for start_sec in starts.values():
            duration = max(0.0, file_duration_sec - start_sec)
            if duration > 0:
                intervals.append((start_sec, file_duration_sec, duration))
    elif starts and file_duration_sec is None:
        for start_sec in starts.values():
            intervals.append((start_sec, start_sec, 0.0))
    return intervals


def check_no_extended_silence(
    silence_intervals: list[tuple[float, float, float]],
    *,
    max_silence_sec: float = DEFAULT_MAX_SILENCE_SEC,
) -> list[str]:
    errors: list[str] = []
    for start, end, duration in silence_intervals:
        dur = duration if duration > 0 else max(0.0, end - start)
        if dur >= max_silence_sec:
            errors.append(
                f"extended silence {dur:.2f}s at {start:.2f}-{end:.2f}s "
                f"(max {max_silence_sec}s below {DEFAULT_SILENCE_THRESHOLD_DB} dB)"
            )
    return errors


def check_source_i2v_audio_muted(edit_spec: EditSpec | dict[str, Any] | None) -> list[str]:
    if edit_spec is None:
        return []
    data = edit_spec.model_dump() if hasattr(edit_spec, "model_dump") else edit_spec
    errors: list[str] = []
    for cut in data.get("cuts") or []:
        if isinstance(cut, dict) and cut.get("mute_source_i2v_audio") is False:
            idx = cut.get("cut_index")
            errors.append(f"cut {idx}: Kling source I2V audio must be muted (mute_source_i2v_audio=False)")
    return errors


def _cue_near_join_window(cue: dict[str, Any]) -> bool:
    start = float(cue.get("start_sec") or cue.get("startSec") or 0)
    return abs(start - JOIN_SFX_TARGET_SEC) <= JOIN_SFX_WINDOW_SEC


def _edit_spec_requires_audio_tracks(spec_data: dict[str, Any]) -> bool:
    if spec_data.get("audio_cues"):
        return True
    for cut in spec_data.get("cuts") or []:
        if isinstance(cut, dict) and cut.get("require_video_sync_sfx"):
            return True
    return False


def _required_edit_spec_audio_cue_ids(spec_data: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for cue in spec_data.get("audio_cues") or []:
        if isinstance(cue, dict):
            cue_id = str(cue.get("cue_id") or "")
            if cue_id:
                ids.append(cue_id)
    for cut in spec_data.get("cuts") or []:
        if isinstance(cut, dict) and cut.get("require_video_sync_sfx"):
            idx = cut.get("cut_index")
            ids.append(f"mirelo_v2a_cut_{idx}")
    return ids


def check_required_sfx_present(
    manifest: dict[str, Any],
    audio_tracks: list[dict[str, Any]] | None,
    *,
    edit_spec: EditSpec | dict[str, Any] | None = None,
) -> list[str]:
    errors: list[str] = []
    tracks = list(audio_tracks or []) if audio_tracks is not None else []
    cues: list[dict[str, Any]] = []
    spec_data: dict[str, Any] | None = None
    if edit_spec is not None:
        spec_data = edit_spec.model_dump() if hasattr(edit_spec, "model_dump") else edit_spec
    elif manifest.get("edit_spec"):
        spec_data = manifest["edit_spec"]
    if spec_data:
        cues = [c for c in (spec_data.get("audio_cues") or []) if isinstance(c, dict)]

    # Legacy manifests (no edit_spec) rely on peak metering unless mix metadata is supplied.
    if spec_data is None and audio_tracks is None:
        return []

    requires_mix_meta = spec_data is not None and _edit_spec_requires_audio_tracks(spec_data)
    required_ids = _required_edit_spec_audio_cue_ids(spec_data) if spec_data else []

    if manifest.get("require_video_call_join_sfx"):
        join_aliases = {"video_call_join", "join_sfx", "video-call-join"}
        found_join = False
        for tr in tracks:
            cue_id = str(tr.get("cue_id") or tr.get("cueId") or "").lower()
            if cue_id in join_aliases or "join" in cue_id:
                if _cue_near_join_window(tr):
                    found_join = True
                    break
        if not found_join:
            for cue in cues:
                cue_id = str(cue.get("cue_id") or "").lower()
                if cue_id in join_aliases or "join" in cue_id:
                    if _cue_near_join_window(cue):
                        found_join = True
                        break
        if not found_join:
            errors.append(
                f"missing video-call join SFX near {JOIN_SFX_TARGET_SEC}s "
                "(require_video_call_join_sfx)"
            )

    if requires_mix_meta and audio_tracks is None:
        for cue_id in required_ids:
            errors.append(
                f"edit_spec audio cue {cue_id!r} missing from rendered audio mix metadata "
                "(audio_tracks sidecar absent)"
            )
    elif audio_tracks is not None:
        rendered_ids = {
            str(tr.get("cue_id") or tr.get("cueId") or "")
            for tr in tracks
            if tr.get("cue_id") or tr.get("cueId")
        }
        for cue_id in required_ids:
            if cue_id not in rendered_ids:
                errors.append(
                    f"edit_spec audio cue {cue_id!r} missing from rendered audio mix metadata"
                )
    return errors


def check_integrated_lufs(meta: dict[str, Any] | None, *, target_lufs: float = TARGET_INTEGRATED_LUFS) -> list[str]:
    """Validate measured integrated LUFS when sidecar provides it."""
    if meta is None:
        return []
    measured = meta.get("integrated_lufs")
    if measured is None:
        return []
    try:
        value = float(measured)
    except (TypeError, ValueError):
        return [f"integrated_lufs sidecar is not numeric: {measured!r}"]
    if abs(value - target_lufs) > LUFS_TOLERANCE:
        return [
            f"integrated loudness {value:.1f} LUFS outside target {target_lufs:.1f}±{LUFS_TOLERANCE:.1f} LUFS"
        ]
    return []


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

        edit_spec = manifest.get("edit_spec")
        if edit_spec:
            errors.extend(check_source_i2v_audio_muted(edit_spec))
        audio_tracks = meta.get("audio_tracks") if meta and "audio_tracks" in meta else None
        if edit_spec or audio_tracks is not None:
            errors.extend(
                check_required_sfx_present(manifest, audio_tracks, edit_spec=edit_spec)
            )
        errors.extend(check_integrated_lufs(meta))

        silence_intervals: list[tuple[float, float, float]] = []
        if meta and meta.get("silence_intervals"):
            raw = meta.get("silence_intervals") or []
            for entry in raw:
                if isinstance(entry, (list, tuple)) and len(entry) >= 3:
                    silence_intervals.append((float(entry[0]), float(entry[1]), float(entry[2])))
        elif not is_fake and manifest.get("edit_spec"):
            if not shutil.which("ffmpeg"):
                errors.append(
                    "ffmpeg required for edit_spec silencedetect QA but not found on PATH"
                )
            else:
                try:
                    proc = subprocess.run(
                        [
                            "ffmpeg",
                            "-hide_banner",
                            "-nostats",
                            "-i",
                            str(mp4_path),
                            "-af",
                            f"silencedetect=noise={DEFAULT_SILENCE_THRESHOLD_DB}dB:d=0.3",
                            "-f",
                            "null",
                            "-",
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=90,
                    )
                    silence_intervals = parse_ffmpeg_silencedetect(
                        proc.stderr, file_duration_sec=duration
                    )
                    if proc.returncode not in (0, None) and not silence_intervals:
                        errors.append(
                            f"silencedetect failed for edit_spec render (exit {proc.returncode})"
                        )
                except (subprocess.SubprocessError, OSError) as exc:
                    errors.append(f"silencedetect could not run for edit_spec render: {exc}")
        errors.extend(check_no_extended_silence(silence_intervals))

        if manifest.get("require_video_call_join_sfx"):
            peak = None
            if is_fake and meta:
                peak = meta.get("join_chime_peak_db")
            elif not is_fake:
                peak = _audio_peak_db_in_window(mp4_path)
            if peak is None and not is_fake and not any(
                "missing video-call join SFX" in e for e in errors
            ):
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