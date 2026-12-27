"""Regression tests for concurrent I2V cache commits and credit preflight."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.nodes import paid_generation_node
from workflow.production.spec_rules import validate_and_build_manifest


class FlakyI2V:
    def __init__(self, *, fail_index: int) -> None:
        self.fail_index = fail_index
        self.calls: list[int] = []

    def generate_clip(self, cut, *, artifact_dir: Path, reference_hash: str, fal_request=None) -> Path:
        self.calls.append(cut.cut_index)
        path = artifact_dir / f"cut_{cut.cut_index}_i2v.mp4"
        if cut.cut_index == self.fail_index:
            raise RuntimeError("simulated provider failure")
        path.write_bytes(b"FAKE")
        return path

    def credit_cost(self) -> float:
        return 1.0


def test_concurrent_i2v_commits_successes_before_raising(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    flaky = FlakyI2V(fail_index=1)
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=flaky,  # type: ignore[arg-type]
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    with pytest.raises(RuntimeError):
        paid_generation_node(state, executors=ex, i2v_max_workers=2)

    index_path = art / "idempotency" / "idempotency_index.json"
    data = json.loads(index_path.read_text(encoding="utf-8"))
    assert any("cut_0_i2v.mp4" in str(v) for v in data.values())


def test_i2v_batch_credit_preflight_uses_total(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 15.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(cost=10.0, calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    out = paid_generation_node(state, executors=ex)
    assert out["outcome"] == "BUDGET_EXCEEDED"
    assert not calls


def test_serial_i2v_stops_after_first_failure(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    flaky = FlakyI2V(fail_index=0)
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=flaky,  # type: ignore[arg-type]
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    with pytest.raises(RuntimeError):
        paid_generation_node(state, executors=ex, i2v_max_workers=1)
    assert flaky.calls == [0]


def test_finalize_does_not_cache_when_charge_fails(tmp_path, monkeypatch):
    from workflow.production.budget import BudgetGuard

    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(cost=1.0, calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    original_charge = BudgetGuard.charge

    charges = {"n": 0}

    def flaky_charge(self, amount, *, label):
        charges["n"] += 1
        if charges["n"] >= 2:
            from workflow.production.budget import BudgetExceededError

            raise BudgetExceededError("cap hit during finalize")
        return original_charge(self, amount, label=label)

    monkeypatch.setattr(BudgetGuard, "charge", flaky_charge)
    out = paid_generation_node(state, executors=ex, i2v_max_workers=2)
    assert out["outcome"] == "BUDGET_EXCEEDED"
    index = json.loads((art / "idempotency" / "idempotency_index.json").read_text(encoding="utf-8"))
    cached = list(index.values())
    assert any("cut_0_i2v" in str(v) for v in cached)
    assert not any("cut_1_i2v" in str(v) for v in cached)


def test_i2v_credit_preflight_blocks_before_generate(tmp_path):
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    art = tmp_path / "art"
    art.mkdir()
    for i in range(2):
        (art / f"keyframe_cut_{i}.json").write_text("{}", encoding="utf-8")

    calls: list[str] = []
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 1.0,
        "max_run_budget_usd": 50.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(cost=10.0, calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    out = paid_generation_node(state, executors=ex)
    assert out["outcome"] == "BUDGET_EXCEEDED"
    assert not calls