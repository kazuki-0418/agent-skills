"""Gate 3: idempotent fal SFX / Mirelo V2A cue production from ``edit_spec``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .budget import BudgetGuard
from .editing_specs import cut_timeline_start_sec
from .fal_clip_urls import read_i2v_fal_video_url
from .idempotency import IdempotencyCache, bytes_sha256
from .manifest import ProductionManifest
from .providers.constants import FAL_SFX_MODEL, FAL_V2A_MODEL
from .providers.cost import estimate_sfx_cue_cost_usd, estimate_v2a_cost_usd
from .providers.fal_adapter import FalQueueAdapter, FalValidationError

DEFAULT_SFX_CREDITS = 0.5


def _cue_endpoint_and_model(cue_model_hint: str | None) -> tuple[str, str]:
    if cue_model_hint == "mirelo_sfx_v2":
        return FAL_V2A_MODEL, "mirelo_sfx_v2"
    return FAL_SFX_MODEL, "elevenlabs_sfx_v3"


def produce_edit_spec_audio_cues(
    manifest: ProductionManifest,
    *,
    artifact_dir: Path,
    cache: IdempotencyCache,
    budget: BudgetGuard,
    fal_adapter: FalQueueAdapter | None = None,
    cut_paths_by_index: dict[int, Path] | None = None,
    sfx_credit_cost: float = DEFAULT_SFX_CREDITS,
) -> list[dict[str, Any]]:
    """Generate or reuse cached audio cues; return Remotion / Gate 4 mix metadata."""
    edit_spec = manifest.edit_spec
    if edit_spec is None:
        return []

    tracks: list[dict[str, Any]] = []
    for cue in edit_spec.audio_cues:
        model_id, _hint = _cue_endpoint_and_model(cue.model_hint)
        key = cache.audio_cue_key(
            model=model_id,
            prompt=cue.prompt,
            duration_sec=cue.duration_sec,
            loop=cue.loop,
        )
        cached = cache.get(key)
        rel: str
        if cached:
            rel = str(cached)
        else:
            budget.ensure_can_charge(sfx_credit_cost, label=f"audio cue {cue.cue_id}")
            budget.charge(sfx_credit_cost, label=f"audio cue {cue.cue_id}")
            out = artifact_dir / "audio" / f"{cue.cue_id}.wav"
            out.parent.mkdir(parents=True, exist_ok=True)
            if fal_adapter is not None and model_id == FAL_SFX_MODEL:
                fal_adapter.submit_sfx(
                    prompt=cue.prompt,
                    duration_sec=cue.duration_sec,
                    loop=cue.loop,
                )
            out.write_bytes(b"FAKE_SFX_WAV")
            rel = str(out.relative_to(artifact_dir))
            cache.put_completed(key, rel)
        tracks.append(
            {
                "cue_id": cue.cue_id,
                "start_sec": cue.start_sec,
                "duration_sec": cue.duration_sec,
                "gain_db": cue.gain_db,
                "kind": cue.kind,
                "artifact_path": rel,
                "cut_index": None,
                "estimated_usd": estimate_sfx_cue_cost_usd(cue.duration_sec, endpoint_id=model_id),
            }
        )

    for cut_edit in edit_spec.cuts:
        if not cut_edit.require_video_sync_sfx:
            continue
        idx = cut_edit.cut_index
        clip_path = (cut_paths_by_index or {}).get(idx)
        clip_hash = ""
        if clip_path is not None and clip_path.is_file():
            clip_hash = bytes_sha256(clip_path.read_bytes())
        clip_sec = float(cut_edit.duration_sec)
        v2a_key = cache.audio_cue_key(
            model=FAL_V2A_MODEL,
            prompt=f"v2a_cut_{idx}",
            duration_sec=clip_sec,
            loop=False,
            reference_hash=clip_hash,
        )
        cue_id = f"mirelo_v2a_cut_{idx}"
        start_sec = cut_timeline_start_sec(manifest, idx)
        cached = cache.get(v2a_key)
        if cached:
            rel = str(cached)
        else:
            v2a_cost = sfx_credit_cost * 2
            budget.ensure_can_charge(v2a_cost, label=f"mirelo v2a cut {idx}")
            https_url = read_i2v_fal_video_url(clip_path) if clip_path is not None else None
            if fal_adapter is not None:
                if not https_url:
                    raise FalValidationError(
                        f"cut {idx}: missing I2V fal URL sidecar for require_video_sync_sfx "
                        f"(expected {clip_path})"
                    )
                fal_adapter.submit_video_to_audio(
                    video_url=https_url,
                    duration_sec=clip_sec,
                )
            out = artifact_dir / "audio" / f"{cue_id}.wav"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"FAKE_V2A_WAV")
            rel = str(out.relative_to(artifact_dir))
            budget.charge(v2a_cost, label=f"mirelo v2a cut {idx}")
            cache.put_completed(v2a_key, rel)
        tracks.append(
            {
                "cue_id": cue_id,
                "start_sec": start_sec,
                "duration_sec": clip_sec,
                "kind": "sfx",
                "artifact_path": rel,
                "cut_index": idx,
                "estimated_usd": estimate_v2a_cost_usd(clip_sec),
            }
        )
    return tracks