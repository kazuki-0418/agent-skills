"""Injectable executors for cheap prep and paid generation (offline tests use fakes)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .fal_clip_urls import write_i2v_fal_video_url
from .manifest import CutI2VSpec, ProductionManifest


class KeyframePreparer(Protocol):
    def prepare_keyframes(self, manifest: ProductionManifest, artifact_dir: Path) -> list[Path]: ...


class PrototypeVideoGenerator(Protocol):
    def generate_prototype(self, cut: CutI2VSpec, artifact_dir: Path) -> Path: ...


class I2VGenerator(Protocol):
    def generate_clip(
        self,
        cut: CutI2VSpec,
        *,
        artifact_dir: Path,
        reference_hash: str,
        fal_request: dict[str, Any] | None = None,
    ) -> Path:
        """Produce a cut MP4.

        Live executors must either write ``<clip>.fal_url.txt`` (HTTPS fal CDN URL)
        or set ``fal_video_url`` / ``video.url`` on the ``fal_request`` dict passed in.
        """

    def credit_cost(self) -> float: ...


class VoiceGenerator(Protocol):
    def synthesize(
        self,
        lines: list[str],
        *,
        voice_id: str,
        artifact_dir: Path,
    ) -> Path: ...

    def credit_cost(self) -> float: ...


class RemotionRenderer(Protocol):
    def render(
        self,
        *,
        manifest: ProductionManifest,
        cut_paths: list[Path],
        audio_path: Path,
        artifact_dir: Path,
        audio_mix: list[dict[str, Any]] | None = None,
        remotion_timeline: dict[str, Any] | None = None,
    ) -> Path: ...

    def credit_cost(self) -> float: ...


@dataclass
class ProductionExecutors:
    keyframes: KeyframePreparer
    prototype: PrototypeVideoGenerator
    i2v: I2VGenerator
    voice: VoiceGenerator
    remotion: RemotionRenderer


class FakeKeyframePreparer:
    def prepare_keyframes(self, manifest: ProductionManifest, artifact_dir: Path) -> list[Path]:
        paths: list[Path] = []
        samples = {"0.0": True, "1.0": True, "3.0": True}
        for cut in manifest.cuts:
            path = artifact_dir / f"keyframe_cut_{cut.cut_index}.json"
            path.write_text(
                __import__("json").dumps(
                    {
                        "kind": "keyframe",
                        "cut": cut.cut_index,
                        "safe_zone_ok": True,
                        "safe_zone_samples": samples,
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            paths.append(path)
        return paths


class FakePrototypeGenerator:
    def generate_prototype(self, cut: CutI2VSpec, artifact_dir: Path) -> Path:
        path = artifact_dir / f"prototype_cut_{cut.cut_index}.mp4"
        path.write_bytes(b"FAKE_PROTO_MP4")
        return path


class FakeI2VGenerator:
    def __init__(self, *, cost: float = 10.0, calls: list[str] | None = None) -> None:
        self.cost = cost
        self.calls = calls if calls is not None else []
        self.fal_requests: list[dict[str, Any] | None] = []

    def generate_clip(
        self,
        cut: CutI2VSpec,
        *,
        artifact_dir: Path,
        reference_hash: str,
        fal_request: dict[str, Any] | None = None,
    ) -> Path:
        self.fal_requests.append(fal_request)
        self.calls.append(f"i2v:{cut.cut_index}:{reference_hash}")
        path = artifact_dir / f"cut_{cut.cut_index}_i2v.mp4"
        path.write_bytes(b"FAKE_I2V_MP4")
        write_i2v_fal_video_url(
            path,
            f"https://fake.fal.test/cuts/{cut.cut_index}/{reference_hash[:16]}.mp4",
        )
        return path

    def credit_cost(self) -> float:
        return self.cost


class FakeVoiceGenerator:
    def __init__(self, *, cost: float = 5.0, calls: list[str] | None = None) -> None:
        self.cost = cost
        self.calls = calls if calls is not None else []

    def synthesize(self, lines: list[str], *, voice_id: str, artifact_dir: Path) -> Path:
        self.calls.append(f"voice:{voice_id}:{len(lines)}")
        path = artifact_dir / "voice_track.mp3"
        path.write_bytes(b"FAKE_AUDIO")
        path.with_suffix(".transcript.json").write_text(
            __import__("json").dumps({"lines": lines}, ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def credit_cost(self) -> float:
        return self.cost


class FakeRemotionRenderer:
    def __init__(self, *, cost: float = 3.0) -> None:
        self.cost = cost

    def render(
        self,
        *,
        manifest: ProductionManifest,
        cut_paths: list[Path],
        audio_path: Path,
        artifact_dir: Path,
        audio_mix: list[dict[str, Any]] | None = None,
        remotion_timeline: dict[str, Any] | None = None,
    ) -> Path:
        path = artifact_dir / "final_reel.mp4"
        mix_tracks = list(audio_mix or [])
        if remotion_timeline is not None:
            (artifact_dir / "remotion_timeline.json").write_text(
                __import__("json").dumps(remotion_timeline, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        meta: dict[str, Any] = {
            "width": 1080,
            "height": 1920,
            "duration_sec": 12.0,
            "has_audio": True,
            "join_chime_peak_db": -12.0 if manifest.require_video_call_join_sfx else None,
            "transcript_path": str(audio_path.with_suffix(".transcript.json")),
            "mute_first_3s_pass": True,
            "sound_on_opening_pass": True,
            "made_with_ai": True,
            "is_ai_generated": True,
        }
        if mix_tracks:
            meta["audio_tracks"] = [
                {
                    "cue_id": t.get("cue_id"),
                    "kind": t.get("kind"),
                    "start_sec": t.get("start_sec"),
                    "duration_sec": t.get("duration_sec"),
                    "path": t.get("artifact_path"),
                }
                for t in mix_tracks
            ]
        if remotion_timeline is not None:
            meta["remotion_timeline_path"] = str(artifact_dir / "remotion_timeline.json")
        path.write_bytes(b"FAKE_RENDER_MP4")
        path.with_suffix(".meta.json").write_text(__import__("json").dumps(meta), encoding="utf-8")
        return path

    def credit_cost(self) -> float:
        return self.cost


def default_fake_executors(i2v_calls: list[str] | None = None) -> ProductionExecutors:
    return ProductionExecutors(
        keyframes=FakeKeyframePreparer(),
        prototype=FakePrototypeGenerator(),
        i2v=FakeI2VGenerator(calls=i2v_calls),
        voice=FakeVoiceGenerator(),
        remotion=FakeRemotionRenderer(),
    )