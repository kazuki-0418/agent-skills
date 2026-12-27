"""LangGraph nodes for the 4-gate production pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langgraph.types import interrupt

from .budget import AmbiguousPaidAPIError, BudgetExceededError, BudgetGuard
from .executors import ProductionExecutors, default_fake_executors
from .idempotency import IdempotencyCache
from .manifest import ProductionManifest
from .qa import MechanicalRenderVerifier, RenderVerifier
from .spec_rules import validate_and_build_manifest
from .state import ProductionState


def _hist(state: ProductionState, node: str, detail: str) -> dict[str, Any]:
    return {"history": [{"node": node, "detail": detail}]}


def production_spec_gate_node(state: ProductionState) -> dict[str, Any]:
    node = "production_spec_gate_node"
    spec_path = Path(state["spec_path"]) if state.get("spec_path") else None
    manifest, errors = validate_and_build_manifest(
        state["draft"],
        pre_production_brief=state.get("pre_production_brief"),
        spec_profile=state.get("spec_profile", "w53_plus"),
        spec_path=spec_path,
    )
    if errors:
        return {
            "gate1_errors": errors,
            "production_manifest": None,
            "next_node": "end",
            "outcome": "REJECTED_SPEC",
            **_hist(state, node, "; ".join(errors)),
        }
    assert manifest is not None
    return {
        "gate1_errors": [],
        "production_manifest": manifest.model_dump(),
        "prototype_cut_index": manifest.prototype_cut_index,
        "next_node": "cheap_stage_prep_node",
        **_hist(state, node, f"manifest ok with {len(manifest.cuts)} cuts"),
    }


def cheap_stage_prep_node(
    state: ProductionState,
    *,
    executors: ProductionExecutors | None = None,
) -> dict[str, Any]:
    """Prepare keyframes and 1-cut prototype only — no interrupt here."""
    node = "cheap_stage_prep_node"
    ex = executors or default_fake_executors()
    manifest = ProductionManifest.model_validate(state["production_manifest"])
    root = Path(state["artifact_dir"])
    root.mkdir(parents=True, exist_ok=True)

    keyframes = ex.keyframes.prepare_keyframes(manifest, root)
    proto_cut = next(c for c in manifest.cuts if c.cut_index == manifest.prototype_cut_index)
    proto_path = ex.prototype.generate_prototype(proto_cut, root)

    return {
        "keyframe_paths": [str(p.relative_to(root)) for p in keyframes],
        "prototype_video_path": str(proto_path.relative_to(root)),
        "next_node": "cheap_stage_approval_node",
        **_hist(state, node, "keyframes and prototype ready"),
    }


def cheap_stage_approval_node(state: ProductionState) -> dict[str, Any]:
    """Gate 2: human approval only — no paid calls in this node."""
    node = "cheap_stage_approval_node"
    payload = {
        "gate": "cheap_stage",
        "prototype_video_path": state.get("prototype_video_path"),
        "keyframe_paths": state.get("keyframe_paths"),
        "prototype_cut_index": state.get("prototype_cut_index"),
    }
    approved = interrupt(payload)
    if not approved:
        return {
            "cheap_stage_approved": False,
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            **_hist(state, node, "cheap stage rejected"),
        }
    return {
        "cheap_stage_approved": True,
        "next_node": "paid_generation_node",
        **_hist(state, node, "cheap stage approved"),
    }


def paid_generation_node(
    state: ProductionState,
    *,
    executors: ProductionExecutors | None = None,
) -> dict[str, Any]:
    """Gate 3: paid I2V, voice, Remotion with idempotency and budget caps."""
    node = "paid_generation_node"
    if state.get("cheap_stage_approved") is not True:
        return {
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            **_hist(state, node, "paid generation blocked: cheap stage not approved"),
        }

    ex = executors or default_fake_executors()
    manifest = ProductionManifest.model_validate(state["production_manifest"])
    root = Path(state["artifact_dir"])
    cache = IdempotencyCache(root / "idempotency")
    budget = BudgetGuard(
        max_credits=state.get("max_credits", 500.0),
        credits_spent=state.get("credits_spent", 0.0),
        per_cut_retry_limit=state.get("per_cut_retry_limit", 2),
        retry_counts=dict(state.get("paid_retry_counts") or {}),
    )

    cut_paths: list[str] = list(state.get("cut_video_paths") or [])
    try:
        for cut in manifest.cuts:
            ref_hash = f"keyframe_{cut.cut_index}"
            key = cache.paid_key(
                operation="buzzy_i2v",
                model="buzzy-ai-i2v",
                prompt=cut.buzzy_i2v_prompt,
                reference_hash=ref_hash,
                params={"timing_sec": cut.timing_sec, "cut_index": cut.cut_index},
            )
            cached = cache.get(key)
            if cached:
                rel = str(cached)
                if rel not in cut_paths:
                    cut_paths.append(rel)
                continue
            try:
                path = ex.i2v.generate_clip(cut, artifact_dir=root, reference_hash=ref_hash)
                budget.charge(ex.i2v.credit_cost(), label=f"i2v cut {cut.cut_index}")
            except AmbiguousPaidAPIError:
                budget.record_retry(f"cut_{cut.cut_index}")
                raise
            rel = str(path.relative_to(root))
            cache.put(key, rel)
            cut_paths.append(rel)

        voice_key = cache.paid_key(
            operation="elevenlabs_tts",
            model="elevenlabs",
            prompt="|".join(manifest.expected_spoken_lines),
            reference_hash=manifest.single_voice_id,
            params={"voice_id": manifest.single_voice_id},
        )
        voice_cached = cache.get(voice_key)
        if voice_cached:
            voice_rel = str(voice_cached)
        else:
            voice_path = ex.voice.synthesize(
                manifest.expected_spoken_lines,
                voice_id=manifest.single_voice_id,
                artifact_dir=root,
            )
            budget.charge(ex.voice.credit_cost(), label="voice")
            voice_rel = str(voice_path.relative_to(root))
            cache.put(voice_key, voice_rel)

        render_key = cache.paid_key(
            operation="remotion_render",
            model="remotion",
            prompt=manifest.format_type,
            reference_hash=voice_rel,
            params={"cuts": cut_paths},
        )
        render_cached = cache.get(render_key)
        if render_cached:
            render_rel = str(render_cached)
        else:
            render_path = ex.remotion.render(
                manifest=manifest,
                cut_paths=[root / p for p in cut_paths],
                audio_path=root / voice_rel,
                artifact_dir=root,
            )
            budget.charge(ex.remotion.credit_cost(), label="remotion")
            render_rel = str(render_path.relative_to(root))
            cache.put(render_key, render_rel)
    except BudgetExceededError as exc:
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": cut_paths,
            "next_node": "end",
            "outcome": "BUDGET_EXCEEDED",
            **_hist(state, node, str(exc)),
        }
    except AmbiguousPaidAPIError as exc:
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            **_hist(state, node, f"ambiguous paid API failure: {exc}"),
        }

    return {
        "cut_video_paths": cut_paths,
        "voice_audio_path": voice_rel,
        "rendered_mp4_path": render_rel,
        "credits_spent": budget.credits_spent,
        "paid_retry_counts": budget.retry_counts,
        "next_node": "post_render_qa_node",
        **_hist(state, node, "paid generation complete"),
    }


def post_render_qa_node(
    state: ProductionState,
    *,
    verifier: RenderVerifier | None = None,
) -> dict[str, Any]:
    node = "post_render_qa_node"
    root = Path(state["artifact_dir"])
    rel = state.get("rendered_mp4_path")
    if not rel:
        return {
            "qa_errors": ["no rendered_mp4_path"],
            "qa_passed": False,
            "next_node": "end",
            "outcome": "QA_FAILED",
            **_hist(state, node, "missing render path"),
        }
    mp4 = root / rel
    v = verifier or MechanicalRenderVerifier()
    errors = v.verify(
        mp4,
        manifest=state.get("production_manifest") or {},
        expected_lines=(state.get("production_manifest") or {}).get("expected_spoken_lines") or [],
    )
    if errors:
        return {
            "qa_errors": errors,
            "qa_passed": False,
            "next_node": "end",
            "outcome": "QA_FAILED",
            **_hist(state, node, "; ".join(errors)),
        }
    return {
        "qa_errors": [],
        "qa_passed": True,
        "next_node": "publish_go_approval_node",
        **_hist(state, node, "mechanical QA passed"),
    }


def publish_go_approval_node(state: ProductionState) -> dict[str, Any]:
    """Gate 4 human publish GO — interrupt only, never auto-publish."""
    node = "publish_go_approval_node"
    go = interrupt(
        {
            "gate": "publish_go",
            "rendered_mp4_path": state.get("rendered_mp4_path"),
            "qa_passed": state.get("qa_passed"),
        }
    )
    if not go:
        return {
            "publish_go": False,
            "next_node": "end",
            "outcome": "AWAITING_PUBLISH_GO",
            **_hist(state, node, "publish GO denied"),
        }
    return {
        "publish_go": True,
        "next_node": "end",
        "outcome": "PASS",
        **_hist(state, node, "publish GO approved"),
    }


def route_production(state: ProductionState) -> str:
    target = state.get("next_node", "end")
    if target == "end":
        return "__end__"
    return target