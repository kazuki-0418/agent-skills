"""LangGraph nodes for the 4-gate production pipeline."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from langgraph.types import interrupt
from pydantic import ValidationError

from integrations.obsidian import VaultError, VaultReader, VaultWriter

from .audio_cues import produce_edit_spec_audio_cues
from .fal_clip_urls import ensure_i2v_fal_url_sidecar
from .budget import AmbiguousPaidAPIError, BudgetExceededError, BudgetGuard, FalBudgetExceededError
from .executors import ProductionExecutors, default_fake_executors
from .idempotency import IdempotencyCache, normalized_hash
from .idempotency_keys import resolve_i2v_cached_artifact
from .editing_specs import export_remotion_timeline_props
from .manifest import ProductionManifest
from .providers.fal_adapter import (
    FalQueueAdapter,
    FalQueueError,
    FalUnpriceableError,
    FalValidationError,
)
from .providers.gate3_pricing import gate3_i2v_estimate_usd
from .providers.i2v_fal_inputs import (
    I2VAssetSpecError,
    resolve_i2v_fal_request_inputs,
    validate_pending_i2v_asset_refs,
)
from .providers.manifest_compat import coerce_production_manifest
from .qa import MechanicalRenderVerifier, RenderVerifier
from .cli_support import keyframe_reference_hash, parse_gate_resume
from .spec_rules import validate_and_build_manifest
from .state import ProductionState
from .learning import derive_visual_breakdown_from_production
from .vault import (
    load_production_vault_context,
    log_production_failures_to_vault,
    log_winning_recipe_to_vault,
    make_production_failure,
    production_topic,
    save_production_tags_for_run,
)


def _hist(state: ProductionState, node: str, detail: str) -> dict[str, Any]:
    return {"history": [{"node": node, "detail": detail}]}


def production_vault_load_node(
    state: ProductionState,
    *,
    reader: VaultReader | None = None,
    writer: VaultWriter | None = None,
) -> dict[str, Any]:
    """Load mistakes/ and related vault context for Gate 1 and downstream gates."""
    node = "production_vault_load_node"
    update: dict[str, Any] = {"next_node": "production_spec_gate_node"}
    detail = "no vault configured"
    try:
        if reader:
            reader.check()
            topic = production_topic(state)
            update["vault_context"] = load_production_vault_context(reader.root, reader, topic)
            detail = f"loaded {len(update['vault_context'])} vault note(s) for {topic!r}"
    except (VaultError, OSError, RuntimeError) as exc:
        update["vault_error"] = str(exc)
        detail = f"vault load warning: {exc}"
    return {**update, **_hist(state, node, detail)}


def production_obsidian_write_node(
    state: ProductionState,
    *,
    writer: VaultWriter | None = None,
) -> dict[str, Any]:
    """Write failures to mistakes/, winners/, and production_tags sidecars."""
    node = "production_obsidian_write_node"
    failures = list(state.get("failures") or [])
    details: list[str] = []
    warnings: list[str] = list(state.get("vault_write_warnings") or [])
    update: dict[str, Any] = {}
    vault_root = writer.root if writer else None
    thread_id = state.get("thread_id")

    if not state.get("visual_breakdown") and state.get("production_manifest"):
        try:
            update["visual_breakdown"] = derive_visual_breakdown_from_production(state)
        except (ValueError, ValidationError, TypeError):
            pass
    state_for_writes: ProductionState = {**state, **update}  # type: ignore[typeddict-item]

    if failures and writer:
        try:
            update["failure_log"] = log_production_failures_to_vault(state_for_writes, writer, failures)
            details.append(f"logged {update['failure_log']}")
        except (VaultError, OSError, ValueError) as exc:
            msg = f"could not log failure: {exc}"
            warnings.append(msg)
            details.append(msg)
    elif failures and not writer:
        details.append(f"{len(failures)} failure(s) recorded in state only (no vault)")

    winner_paths: list[str] = list(state.get("winner_logs") or [])
    primary_winner = state.get("winner_log")

    if writer and state.get("cheap_stage_approved") and not state.get("gate2_winner_log"):
        try:
            gate2_path = log_winning_recipe_to_vault(state_for_writes, writer, gate=2, thread_id=thread_id)
            update["gate2_winner_log"] = gate2_path
            winner_paths.append(gate2_path)
            details.append(f"logged gate2 winner {gate2_path}")
        except (VaultError, OSError, ValueError, AttributeError, TypeError) as exc:
            msg = f"could not log gate2 winner: {exc}"
            warnings.append(msg)
            details.append(msg)

    if writer and state.get("outcome") == "PASS" and state.get("publish_go") and not state.get("winner_log"):
        try:
            gate4_path = log_winning_recipe_to_vault(state_for_writes, writer, gate=4, thread_id=thread_id)
            update["winner_log"] = gate4_path
            primary_winner = gate4_path
            winner_paths.append(gate4_path)
            details.append(f"logged gate4 winner {gate4_path}")
        except (VaultError, OSError, ValueError, AttributeError, TypeError) as exc:
            msg = f"could not log gate4 winner: {exc}"
            warnings.append(msg)
            details.append(msg)

    if winner_paths:
        update["winner_logs"] = winner_paths

    should_tag = bool(state.get("outcome")) or bool(state.get("production_manifest"))
    if should_tag:
        try:
            tags = save_production_tags_for_run(
                state_for_writes,
                vault_root=vault_root,
                thread_id=thread_id,
                winner_log=primary_winner,
            )
            update["production_tags"] = tags
            details.append("saved production_tags sidecar")
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            msg = f"could not save production_tags: {exc}"
            warnings.append(msg)
            details.append(msg)

    if warnings:
        update["vault_write_warnings"] = warnings
    if state.get("vault_error"):
        details.append(f"vault load warning was set: {state['vault_error']}")
    return {**update, **_hist(state, node, "; ".join(details) or "nothing to log")}


def production_spec_gate_node(state: ProductionState) -> dict[str, Any]:
    node = "production_spec_gate_node"
    spec_path = Path(state["spec_path"]) if state.get("spec_path") else None
    manifest, errors = validate_and_build_manifest(
        state["draft"],
        pre_production_brief=state.get("pre_production_brief"),
        spec_profile=state.get("spec_profile", "w53_plus"),
        spec_path=spec_path,
        vault_context=list(state.get("vault_context") or []),
    )
    if errors:
        reason = "; ".join(errors)
        return {
            "gate1_errors": errors,
            "production_manifest": None,
            "next_node": "end",
            "outcome": "REJECTED_SPEC",
            "failures": [
                make_production_failure(node, "REJECTED_SPEC", reason, missing=errors),
            ],
            **_hist(state, node, reason),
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
    manifest = ProductionManifest.model_validate(
        coerce_production_manifest(state["production_manifest"])
    )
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
    approved = parse_gate_resume(interrupt(payload))
    if not approved:
        return {
            "cheap_stage_approved": False,
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            "failures": [
                make_production_failure(node, "MAX_RETRIES", "cheap stage human rejection"),
            ],
            **_hist(state, node, "cheap stage rejected"),
        }
    return {
        "cheap_stage_approved": True,
        "next_node": "paid_generation_node",
        **_hist(state, node, "cheap stage approved"),
    }


def remotion_render_cache_key(
    cache: IdempotencyCache,
    manifest: ProductionManifest,
    *,
    voice_rel: str,
    cut_paths: list[str],
    audio_mix_meta: list[dict[str, Any]],
) -> str:
    edit_hash = ""
    if manifest.edit_spec is not None:
        edit_hash = normalized_hash(manifest.edit_spec.model_dump(mode="json"))
    audio_paths = sorted(
        str(t.get("artifact_path") or "") for t in audio_mix_meta if t.get("artifact_path")
    )
    return cache.paid_key(
        operation="remotion_render",
        model="remotion",
        prompt=manifest.format_type,
        reference_hash=voice_rel,
        params={
            "cuts": cut_paths,
            "edit_spec_hash": edit_hash,
            "audio_mix_paths": audio_paths,
        },
    )


def paid_generation_node(
    state: ProductionState,
    *,
    executors: ProductionExecutors | None = None,
    cost_estimator: Callable[..., Any] | None = None,
    fal_adapter: FalQueueAdapter | None = None,
    i2v_max_workers: int = 8,
) -> dict[str, Any]:
    """Gate 3: paid I2V, voice, Remotion with idempotency and budget caps."""
    node = "paid_generation_node"
    if state.get("cheap_stage_approved") is not True:
        reason = "paid generation blocked: cheap stage not approved"
        return {
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            "failures": [make_production_failure(node, "MAX_RETRIES", reason)],
            **_hist(state, node, reason),
        }

    ex = executors or default_fake_executors()
    manifest = ProductionManifest.model_validate(
        coerce_production_manifest(state["production_manifest"])
    )
    root = Path(state["artifact_dir"])
    cache = IdempotencyCache(root / "idempotency")
    budget = BudgetGuard(
        max_credits=state.get("max_credits", 500.0),
        credits_spent=state.get("credits_spent", 0.0),
        per_cut_retry_limit=state.get(
            "per_cut_retry_limit",
            (state.get("production_manifest") or {}).get("max_i2v_retries_per_cut", 3),
        ),
        retry_counts=dict(state.get("paid_retry_counts") or {}),
    )

    cut_paths: list[str] = list(state.get("cut_video_paths") or [])
    keyframe_paths = list(state.get("keyframe_paths") or [])

    def _run_paid(
        *,
        cache_key: str,
        cost: float,
        label: str,
        produce: Any,
        prefilled: str | None = None,
    ) -> str:
        if prefilled is not None:
            return prefilled
        cached = cache.get(cache_key)
        if cached:
            return str(cached)
        budget.ensure_can_charge(cost, label=label)
        try:
            artifact_path = produce()
        except AmbiguousPaidAPIError:
            raise
        rel = str(artifact_path.relative_to(root))
        budget.charge(cost, label=label)
        cache.put_completed(cache_key, rel)
        return rel

    cut_results: dict[int, str] = {}

    def _cut_paths_including_partial() -> list[str]:
        merged = list(cut_paths)
        for cut in manifest.cuts:
            rel = cut_results.get(cut.cut_index)
            if rel and rel not in merged:
                merged.append(rel)
        return merged

    try:
        i2v_jobs: list[dict[str, Any]] = []
        for cut in manifest.cuts:
            ref_hash = keyframe_reference_hash(root, keyframe_paths, cut.cut_index)
            write_key, cached_rel = resolve_i2v_cached_artifact(
                cache,
                manifest=manifest,
                cut=cut,
                reference_hash=ref_hash,
            )
            prefilled = None
            if cached_rel is not None:
                prefilled = str((root / cached_rel).relative_to(root))
            i2v_jobs.append(
                {
                    "cut": cut,
                    "ref_hash": ref_hash,
                    "write_key": write_key,
                    "prefilled": prefilled,
                    "fal_request": None,
                }
            )

        pending_for_assets = [job["cut"] for job in i2v_jobs if job["prefilled"] is None]
        validate_pending_i2v_asset_refs(manifest=manifest, pending_cuts=pending_for_assets)
        for job in i2v_jobs:
            if job["prefilled"] is None:
                job["fal_request"] = resolve_i2v_fal_request_inputs(
                    manifest=manifest,
                    cut=job["cut"],
                    artifact_dir=root,
                    keyframe_paths=keyframe_paths,
                )

        uncached_count = sum(1 for job in i2v_jobs if job["prefilled"] is None)
        max_run_budget_usd = float(state.get("max_run_budget_usd", 5.0))
        estimated_usd, pricing_mode = gate3_i2v_estimate_usd(
            manifest,
            uncached_count,
            cost_estimator=cost_estimator,
            fal_adapter=fal_adapter,
            use_live_pricing=bool(state.get("gate3_use_live_pricing")),
            require_live_pricing=bool(state.get("gate3_require_live_pricing")),
        )
        if estimated_usd > max_run_budget_usd:
            detail = (
                f"Gate 3 fal pre-flight budget blocked: estimated uncached I2V "
                f"${estimated_usd:.4f} ({pricing_mode}) exceeds max_run_budget_usd="
                f"${max_run_budget_usd:.2f} for {uncached_count} cut(s) before any paid POST"
            )
            raise FalBudgetExceededError(detail)
    except I2VAssetSpecError as exc:
        detail = str(exc)
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": cut_paths,
            "next_node": "end",
            "outcome": "REJECTED_SPEC",
            "failures": [make_production_failure(node, "REJECTED_SPEC", detail)],
            **_hist(state, node, detail),
        }
    except FalUnpriceableError as exc:
        detail = f"Gate 3 fal pricing guard failed: {exc}"
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": cut_paths,
            "next_node": "end",
            "outcome": "PRICING_UNAVAILABLE",
            "failures": [make_production_failure(node, "PRICING_UNAVAILABLE", detail)],
            **_hist(state, node, detail),
        }
    except FalBudgetExceededError as exc:
        detail = str(exc)
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": cut_paths,
            "next_node": "end",
            "outcome": "BUDGET_EXCEEDED",
            "failures": [make_production_failure(node, "BUDGET_EXCEEDED", detail)],
            **_hist(state, node, detail),
        }

    for job in i2v_jobs:
        if job["prefilled"] is not None:
            rel = str(job["prefilled"])
            cut_results[job["cut"].cut_index] = rel
            ensure_i2v_fal_url_sidecar(
                cache,
                write_key=job["write_key"],
                clip_path=root / rel,
                fal_request=job.get("fal_request"),
            )

    pending = [job for job in i2v_jobs if job["prefilled"] is None]
    i2v_unit_cost = ex.i2v.credit_cost()

    try:
        if pending:
            budget.ensure_can_charge(
                i2v_unit_cost * len(pending),
                label=f"i2v batch ({len(pending)} uncached cut(s))",
            )

        def _generate_clip_only(job: dict[str, Any]) -> tuple[int, str, str]:
            cut = job["cut"]
            ref_hash = job["ref_hash"]
            fal_request: dict[str, Any] = dict(job["fal_request"] or {})
            try:
                artifact_path = ex.i2v.generate_clip(
                    cut,
                    artifact_dir=root,
                    reference_hash=ref_hash,
                    fal_request=fal_request,
                )
            except AmbiguousPaidAPIError:
                budget.record_retry(f"cut_{cut.cut_index}")
                raise
            ensure_i2v_fal_url_sidecar(
                cache,
                write_key=job["write_key"],
                clip_path=artifact_path,
                fal_request=fal_request,
            )
            rel = str(artifact_path.relative_to(root))
            return cut.cut_index, job["write_key"], rel

        def _finalize_paid_i2v(idx: int, write_key: str, rel: str) -> None:
            cached = cache.get(write_key)
            if cached:
                rel_cached = str(cached)
                cut_results[idx] = rel_cached
                ensure_i2v_fal_url_sidecar(
                    cache,
                    write_key=write_key,
                    clip_path=root / rel_cached,
                )
                return
            budget.charge(i2v_unit_cost, label=f"i2v cut {idx}")
            cache.put_completed(write_key, rel)
            ensure_i2v_fal_url_sidecar(
                cache,
                write_key=write_key,
                clip_path=root / rel,
            )
            cut_results[idx] = rel

        if pending:
            workers = min(i2v_max_workers, max(1, len(pending)))
            i2v_errors: list[BaseException] = []

            def _process_generated(idx: int, write_key: str, rel: str) -> None:
                try:
                    _finalize_paid_i2v(idx, write_key, rel)
                except AmbiguousPaidAPIError:
                    budget.record_retry(f"cut_{idx}")
                    raise

            if workers == 1:
                for job in pending:
                    idx, write_key, rel = _generate_clip_only(job)
                    _process_generated(idx, write_key, rel)
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = {pool.submit(_generate_clip_only, job): job for job in pending}
                    for future in as_completed(futures):
                        try:
                            idx, write_key, rel = future.result()
                            _process_generated(idx, write_key, rel)
                        except BaseException as exc:
                            i2v_errors.append(exc)

            if i2v_errors:
                raise i2v_errors[0]

        cut_paths[:] = _cut_paths_including_partial()

        voice_key = cache.paid_key(
            operation="elevenlabs_tts",
            model="elevenlabs",
            prompt="|".join(manifest.expected_spoken_lines),
            reference_hash=manifest.single_voice_id,
            params={"voice_id": manifest.single_voice_id},
        )
        voice_rel = _run_paid(
            cache_key=voice_key,
            cost=ex.voice.credit_cost(),
            label="voice",
            produce=lambda: ex.voice.synthesize(
                manifest.expected_spoken_lines,
                voice_id=manifest.single_voice_id,
                artifact_dir=root,
            ),
        )

        cut_paths_by_index = {
            idx: root / rel for idx, rel in ((c.cut_index, cut_results.get(c.cut_index)) for c in manifest.cuts) if rel
        }
        audio_mix_meta: list[dict[str, Any]] = []
        if manifest.edit_spec is not None:
            audio_mix_meta = produce_edit_spec_audio_cues(
                manifest,
                artifact_dir=root,
                cache=cache,
                budget=budget,
                fal_adapter=fal_adapter,
                cut_paths_by_index=cut_paths_by_index,
            )

        remotion_timeline = (
            export_remotion_timeline_props(manifest) if manifest.edit_spec is not None else None
        )
        render_key = remotion_render_cache_key(
            cache,
            manifest,
            voice_rel=voice_rel,
            cut_paths=cut_paths,
            audio_mix_meta=audio_mix_meta,
        )
        render_rel = _run_paid(
            cache_key=render_key,
            cost=ex.remotion.credit_cost(),
            label="remotion",
            produce=lambda: ex.remotion.render(
                manifest=manifest,
                cut_paths=[root / p for p in cut_paths],
                audio_path=root / voice_rel,
                artifact_dir=root,
                audio_mix=audio_mix_meta,
                remotion_timeline=remotion_timeline,
            ),
        )
    except BudgetExceededError as exc:
        detail = str(exc)
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": _cut_paths_including_partial(),
            "next_node": "end",
            "outcome": "BUDGET_EXCEEDED",
            "failures": [make_production_failure(node, "BUDGET_EXCEEDED", detail)],
            **_hist(state, node, detail),
        }
    except FalValidationError as exc:
        detail = f"paid fal validation failed: {exc}"
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": _cut_paths_including_partial(),
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            "failures": [make_production_failure(node, "MAX_RETRIES", detail)],
            **_hist(state, node, detail),
        }
    except FalQueueError as exc:
        detail = f"paid fal queue failure: {exc}"
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": _cut_paths_including_partial(),
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            "failures": [make_production_failure(node, "MAX_RETRIES", detail)],
            **_hist(state, node, detail),
        }
    except AmbiguousPaidAPIError as exc:
        detail = f"ambiguous paid API failure: {exc}"
        return {
            "credits_spent": budget.credits_spent,
            "paid_retry_counts": budget.retry_counts,
            "cut_video_paths": _cut_paths_including_partial(),
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            "failures": [make_production_failure(node, "MAX_RETRIES", detail)],
            **_hist(state, node, detail),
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
        artifact_dir=root,
        keyframe_paths=list(state.get("keyframe_paths") or []),
    )
    if errors:
        detail = "; ".join(errors)
        return {
            "qa_errors": errors,
            "qa_passed": False,
            "next_node": "end",
            "outcome": "QA_FAILED",
            "failures": [make_production_failure(node, "QA_FAILED", detail, missing=errors)],
            **_hist(state, node, detail),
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
    go = parse_gate_resume(
        interrupt(
            {
                "gate": "publish_go",
                "rendered_mp4_path": state.get("rendered_mp4_path"),
                "qa_passed": state.get("qa_passed"),
            }
        )
    )
    if not go:
        return {
            "publish_go": False,
            "next_node": "end",
            "outcome": "MAX_RETRIES",
            "failures": [
                make_production_failure(node, "MAX_RETRIES", "publish GO human rejection"),
            ],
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
        return "production_obsidian_write_node"
    return target


def route_from_vault_load(state: ProductionState) -> str:
    return state.get("next_node", "production_spec_gate_node")