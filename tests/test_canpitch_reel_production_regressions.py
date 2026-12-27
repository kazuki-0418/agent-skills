"""Regression tests for PR #14 review findings (CLI interrupt, QA ffmpeg, idempotency)."""

from __future__ import annotations

import json
import shutil
import types
from pathlib import Path

import pytest
import yaml

from conftest import CANPITCH_BRIEF
from test_canpitch_reel_domain import REEL
from workflow import __main__ as workflow_cli
from workflow.production import __main__ as production_cli
from workflow.production.cli_support import keyframe_reference_hash, merge_stream_update
from workflow.production.executors import FakeI2VGenerator, ProductionExecutors, default_fake_executors
from workflow.production.idempotency import IdempotencyCache
from workflow.production.nodes import paid_generation_node
from workflow.production.qa import MechanicalRenderVerifier
from workflow.production.providers.constants import FAL_I2V_MODEL
from workflow.production.spec_rules import load_spec_text, validate_and_build_manifest


def test_merge_stream_update_handles_interrupt_node_key():
    state = {"next_node": "cheap_stage_approval_node"}
    assert merge_stream_update(state, "__interrupt__", (object(),)) is True
    assert state["outcome"] == "AWAITING_CHEAP_APPROVAL"
    state2 = {"next_node": "publish_go_approval_node"}
    assert merge_stream_update(state2, "__interrupt__", ()) is True
    assert state2["outcome"] == "AWAITING_PUBLISH_GO"


def test_keyframe_bytes_change_idempotency_key(tmp_path):
    art = tmp_path / "art"
    art.mkdir()
    k0 = art / "keyframe_cut_0.json"
    k0.write_text('{"bytes": 1}', encoding="utf-8")
    h1 = keyframe_reference_hash(art, ["keyframe_cut_0.json"], 0)
    k0.write_text('{"bytes": 2}', encoding="utf-8")
    h2 = keyframe_reference_hash(art, ["keyframe_cut_0.json"], 0)
    assert h1 != h2
    cache = IdempotencyCache(art / "idem")
    key1 = cache.paid_key(
        operation="fal_i2v",
        model=FAL_I2V_MODEL,
        prompt="p",
        reference_hash=h1,
        params={"cut_index": 0, "provider": "fal.ai"},
    )
    key2 = cache.paid_key(
        operation="fal_i2v",
        model=FAL_I2V_MODEL,
        prompt="p",
        reference_hash=h2,
        params={"cut_index": 0, "provider": "fal.ai"},
    )
    assert key1 != key2


def test_cache_before_charge_survives_simulated_crash(tmp_path):
    """After put_completed, resume must not call paid I2V again (no double charge)."""
    art = tmp_path / "art"
    art.mkdir()
    k0 = art / "keyframe_cut_0.json"
    k0.write_text("{}", encoding="utf-8")
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    cache = IdempotencyCache(art / "idempotency")
    cut = manifest.cuts[0]
    ref = keyframe_reference_hash(art, ["keyframe_cut_0.json"], 0)
    key = cache.paid_key(
        operation="fal_i2v",
        model=manifest.video_model,
        prompt=cut.i2v_prompt,
        reference_hash=ref,
        params={
            "timing_sec": cut.timing_sec,
            "cut_index": 0,
            "provider": manifest.provider,
        },
    )
    clip = art / "cut_0_i2v.mp4"
    clip.write_bytes(b"FAKE_I2V_MP4")
    cache.put_completed(key, "cut_0_i2v.mp4")

    calls: list[str] = []
    state = {
        "cheap_stage_approved": True,
        "artifact_dir": str(art),
        "production_manifest": manifest.model_dump(),
        "keyframe_paths": ["keyframe_cut_0.json", "keyframe_cut_1.json"],
        "max_credits": 500.0,
        "credits_spent": 0.0,
        "per_cut_retry_limit": 2,
        "paid_retry_counts": {},
        "cut_video_paths": [],
    }
    art.mkdir(parents=True, exist_ok=True)
    (art / "keyframe_cut_1.json").write_text("{}", encoding="utf-8")
    ex = ProductionExecutors(
        keyframes=default_fake_executors().keyframes,
        prototype=default_fake_executors().prototype,
        i2v=FakeI2VGenerator(calls=calls),
        voice=default_fake_executors().voice,
        remotion=default_fake_executors().remotion,
    )
    paid_generation_node(state, executors=ex)
    assert not any(c.startswith("i2v:0:") for c in calls)


def test_load_spec_text_rejects_drifted_spec(tmp_path):
    spec = tmp_path / "bad-spec.md"
    spec.write_text("# incomplete spec\n", encoding="utf-8")
    with pytest.raises(ValueError, match="canonical anchors"):
        load_spec_text(spec)


def _manifest_dict() -> dict:
    manifest, _ = validate_and_build_manifest(REEL, pre_production_brief=CANPITCH_BRIEF)
    assert manifest is not None
    return manifest.model_dump()


def _keyframe_json(path: Path, *, ok: bool = True) -> None:
    path.write_text(
        json.dumps(
            {
                "safe_zone_ok": ok,
                "safe_zone_samples": {"0.0": ok, "1.0": ok, "3.0": ok},
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.ffmpeg
def test_mechanical_verifier_real_mp4_join_chime_and_resolution(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")

    import subprocess

    verifier = MechanicalRenderVerifier()
    manifest = _manifest_dict()

    good = tmp_path / "good.mp4"
    silent = tmp_path / "silent.mp4"
    bad_res = tmp_path / "bad_res.mp4"

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=1080x1920:d=6:r=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=0.35",
            "-filter_complex",
            "[1]adelay=500|500,volume=2[a];[0:v][a]concat=n=1:v=1:a=1[outv][outa]",
            "-map",
            "[outv]",
            "-map",
            "[outa]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(good),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=1080x1920:d=6:r=30",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=mono",
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(silent),
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=720x1280:d=6:r=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=1000:duration=0.35",
            "-filter_complex",
            "[1]adelay=500|500,volume=2[a];[0:v][a]concat=n=1:v=1:a=1[outv][outa]",
            "-map",
            "[outv]",
            "-map",
            "[outa]",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(bad_res),
        ],
        check=True,
        capture_output=True,
    )

    kdir = tmp_path / "kf"
    kdir.mkdir()
    _keyframe_json(kdir / "keyframe_cut_0.json")
    _keyframe_json(kdir / "keyframe_cut_1.json")
    lines = manifest["expected_spoken_lines"]
    _publish_meta = {
        "transcript_path": str(_write_transcript(tmp_path, lines)),
        "mute_first_3s_pass": True,
        "sound_on_opening_pass": True,
        "made_with_ai": True,
        "is_ai_generated": True,
    }
    good.with_suffix(".meta.json").write_text(
        json.dumps(_publish_meta),
        encoding="utf-8",
    )
    silent.with_suffix(".meta.json").write_text(
        json.dumps({"transcript_path": str(_write_transcript(tmp_path, lines))}),
        encoding="utf-8",
    )
    bad_res.with_suffix(".meta.json").write_text(
        json.dumps({"transcript_path": str(_write_transcript(tmp_path, lines))}),
        encoding="utf-8",
    )

    good_err = verifier.verify(
        good,
        manifest=manifest,
        expected_lines=lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert not good_err

    silent_err = verifier.verify(
        silent,
        manifest=manifest,
        expected_lines=lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert any("join chime too quiet" in e for e in silent_err)

    res_err = verifier.verify(
        bad_res,
        manifest=manifest,
        expected_lines=lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert any("1080x1920" in e for e in res_err)

    bad_kf = kdir / "keyframe_cut_0.json"
    _keyframe_json(bad_kf, ok=False)
    kf_err = verifier.verify(
        good,
        manifest=manifest,
        expected_lines=lines,
        artifact_dir=kdir,
        keyframe_paths=["keyframe_cut_0.json", "keyframe_cut_1.json"],
    )
    assert any("safe_zone" in e for e in kf_err)


def _write_transcript(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "t.json"
    path.write_text(json.dumps({"lines": lines}), encoding="utf-8")
    return path


def test_production_cli_e2e_interrupt_resume(tmp_path, capsys):
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(REEL, ensure_ascii=False), encoding="utf-8")
    brief_path = tmp_path / "brief.yaml"
    brief_path.write_text(yaml.safe_dump(CANPITCH_BRIEF, allow_unicode=True), encoding="utf-8")
    art = tmp_path / "artifacts"
    db = tmp_path / "prod.sqlite"
    tid = "cli-e2e-thread"

    code1 = production_cli.main(
        [
            "--draft-json",
            str(draft_path),
            "--brief",
            str(brief_path),
            "--artifact-dir",
            str(art),
            "--checkpoint-db",
            str(db),
            "--thread-id",
            tid,
        ]
    )
    assert code1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1.get("outcome") in ("AWAITING_CHEAP_APPROVAL", None) or out1.get("prototype_video_path")

    def _resume() -> int:
        return production_cli.main(
            [
                "--draft-json",
                str(draft_path),
                "--brief",
                str(brief_path),
                "--artifact-dir",
                str(art),
                "--checkpoint-db",
                str(db),
                "--thread-id",
                tid,
                "--resume",
                "true",
            ]
        )

    assert _resume() == 0
    mid = json.loads(capsys.readouterr().out)
    if mid.get("outcome") != "PASS":
        assert _resume() == 0
    final = json.loads(capsys.readouterr().out)
    if final.get("outcome") != "PASS":
        assert _resume() == 0
        final = json.loads(capsys.readouterr().out)
    assert final.get("outcome") == "PASS"
    assert final.get("rendered_mp4_path")


def test_workflow_main_production_resume(tmp_path, monkeypatch, capsys):
    brief_path = tmp_path / "brief.yaml"
    brief_path.write_text(yaml.safe_dump(CANPITCH_BRIEF, allow_unicode=True), encoding="utf-8")
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(REEL, ensure_ascii=False), encoding="utf-8")
    db = tmp_path / "combo.sqlite"
    art = tmp_path / "prod_art"
    tid = "combo-thread"

    pass_state = {
        "outcome": "PASS",
        "draft": REEL,
        "needs_human_review": False,
        "pre_production_brief": CANPITCH_BRIEF,
        "history": [],
    }

    class ScriptGraph:
        def stream(self, run_input, **_kwargs):
            if run_input is not None:
                yield {"script_done": dict(pass_state)}

        def get_state(self, _cfg):
            return types.SimpleNamespace(values=dict(pass_state), next=())

    monkeypatch.setattr(workflow_cli, "build_graph", lambda **_kw: ScriptGraph())

    code1 = workflow_cli.main(
        [
            "task",
            "--domain",
            "canpitch_reel",
            "--brief",
            str(brief_path),
            "--vault",
            str(tmp_path / "vault"),
            "--checkpoint-db",
            str(db),
            "--thread-id",
            tid,
            "--production",
            "--production-artifact-dir",
            str(art),
        ]
    )
    assert code1 == 0
    capsys.readouterr()

    def _prod_resume() -> tuple[int, dict]:
        code = workflow_cli.main(
            [
                "task",
                "--domain",
                "canpitch_reel",
                "--brief",
                str(brief_path),
                "--vault",
                str(tmp_path / "vault"),
                "--checkpoint-db",
                str(db),
                "--thread-id",
                tid,
                "--production",
                "--production-artifact-dir",
                str(art),
                "--production-resume",
                "true",
            ]
        )
        payload = json.loads(capsys.readouterr().out)
        return code, payload

    code, payload = _prod_resume()
    assert code == 0
    prod = payload.get("production") or {}
    while prod.get("waiting_on_interrupt") and prod.get("outcome") != "PASS":
        code, payload = _prod_resume()
        assert code == 0
        prod = payload.get("production") or {}
    assert prod.get("outcome") == "PASS"
    assert prod.get("rendered_mp4_path")