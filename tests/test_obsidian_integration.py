"""Obsidian / LLM wiki integration: required cases 6-11, plus reuse, context loading and saving."""

from __future__ import annotations

import os
from uuid import UUID

import pytest
import yaml
from conftest import (
    COST, COST_FINDING, ESCALATE, EVIDENCE, FAILURE_MODES, FIX, FULL_RESEARCH, LOAD, PASS, RESEARCH, TASK,
    VALID_DRAFT, WRITE, C, G, R, Script, V,
    assert_provenance, draft_with, files, finding, frontmatter, put, research, run, seed, steps,
)  # fmt: skip

from integrations.obsidian import DEFAULT_MAX_CHARS, UnverifiedWriteError, VaultError, VaultReader, VaultWriter
from integrations.obsidian.reader import MAX_FILE_CHARS
from workflow import TECHNICAL_ARTICLE, build_graph, initial_state
from workflow.nodes import _fit, _merge, obsidian_write_node
from workflow.schemas import Finding

NOTE = f"{VALID_DRAFT['title']}.md"
APPROVED = {"schema_valid": True, "verdict": "PASS"}


def save(vault, title="Note", body="Body\n", **meta):
    return VaultWriter(vault).write_note(title, meta, body, **APPROVED)


# --- Case 6: unusable vault -----------------------------------------------


def assert_clean_vault_error(result, fakes):
    assert [e["node"] for e in result["history"]] == [LOAD, WRITE]
    assert all(fake.calls == [] for fake in fakes.values())  # no LLM call is wasted
    assert result["outcome"] == "ESCALATE_HUMAN"
    assert result["needs_human_review"] is True
    assert result["vault_error"]
    assert result["saved_note"] is result["failure_log"] is None


def test_case_06_missing_vault_path_escalates_without_crashing(tmp_path):
    missing = tmp_path / "nowhere"
    assert_clean_vault_error(*run(vault=missing))
    assert not missing.exists()


def test_case_06_vault_path_that_is_a_file_escalates(tmp_path):
    assert_clean_vault_error(*run(vault=put(tmp_path, "vault.md", "x")))


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
@pytest.mark.parametrize("mode", [0o000, 0o500], ids=["unreadable", "read-only"])
@pytest.mark.parametrize("folder", [".", "wiki"])
def test_case_06_permission_error_escalates_without_crashing(vault, folder, mode):
    locked = vault / folder
    locked.mkdir(exist_ok=True)
    locked.chmod(mode)
    try:
        assert_clean_vault_error(*run(vault=vault))
    finally:
        locked.chmod(0o700)


def test_case_06_write_failure_after_pass_escalates(vault, monkeypatch):
    """The disk can still fail after the check at the start of the run."""

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", full)
    monkeypatch.setattr("builtins.open", full)
    result, _ = run(vault=vault)
    monkeypatch.undo()
    assert result["outcome"] == "ESCALATE_HUMAN"
    assert result["needs_human_review"] is True
    assert "No space left" in result["human_review_reason"]
    assert files(vault) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_case_06_one_unreadable_note_is_skipped(vault):
    seed(vault, finding())
    locked = put(vault, "wiki/locked.md", "secret")
    locked.chmod(0)
    assert run(vault=vault)[0]["research_skipped"] is True


# --- Case 7: empty notes and broken frontmatter ---------------------------

BROKEN = {
    "unclosed list": "---\ntopic: [broken\n---\nkeep me\n",
    "never closed": "---\ntopic: x\nkeep me\n",
    "not a mapping": "---\n- a\n- b\n---\nkeep me\n",
    "impossible date": "---\ncreated: 2026-13-45\n---\nkeep me\n",
    "evidence is text": "---\nevidence: none\n---\nkeep me\n",
    "deep nesting": f"---\na: {'[' * 5000}\n---\nkeep me\n",
}


@pytest.mark.parametrize("text", BROKEN.values(), ids=BROKEN.keys())
def test_case_07_broken_frontmatter_falls_back_to_raw_text(vault, text):
    path = put(vault, f"wiki/{TASK}.md", text)
    put(vault, "playbooks/p.md", text)
    put(vault, "AGENTS.md", text)
    (note,) = VaultReader(vault).find(TASK)
    assert "keep me" in note.body
    assert note.evidence == []
    result, _ = run(vault=vault)
    assert result["wiki_result"]["status"] == "miss"
    assert result["outcome"] == "PASS"
    assert path.read_text(encoding="utf-8") == text


def test_case_07_empty_notes_are_skipped(vault):
    for name in ("AGENTS.md", f"wiki/{TASK}.md", "wiki/index.md", "playbooks/a.md", "mistakes/b.md"):
        put(vault, name, "")
    put(vault, "playbooks/blank.md", " \n\n")
    result, _ = run(vault=vault)
    assert result["vault_context"] == []
    assert result["outcome"] == "PASS"


def test_case_07_bytes_that_are_not_utf8_do_not_crash(vault):
    put(vault, "playbooks/latin.md", "").write_bytes(b"caf\xe9 rules")
    (note,) = run(vault=vault)[0]["vault_context"]
    assert note["content"].endswith("rules")


# --- Case 8: context overflow ---------------------------------------------


def test_case_08_huge_notes_are_trimmed_by_priority(vault):
    seed(vault, finding()).open("a", encoding="utf-8").write("topic " * 50_000)
    put(vault, "AGENTS.md", "agents " * 50_000)
    for index in range(20):
        put(vault, f"playbooks/{index:02}.md", "play " * 50_000)
    context = VaultReader(vault, max_chars=9_000).load_context(TASK)
    assert sum(len(note["content"]) for note in context) <= 9_000
    # Best match first, and no single note may crowd out the next priority.
    assert [note["kind"] for note in context] == ["wiki", "agents", "playbooks"]
    assert all("trimmed" in note["content"] for note in context)


def test_case_08_budget_reaches_every_agent_through_the_graph(vault):
    put(vault, "AGENTS.md", "agents " * 50_000)
    seed(vault, finding(), *(finding(f"other {n}", excerpt_or_fact="x" * 1000 + str(n)) for n in range(50)))
    graph_fakes = {
        "researcher": Script(*FULL_RESEARCH), "generator": Script(VALID_DRAFT), "critic": Script(PASS),
    }  # fmt: skip
    graph = build_graph(**graph_fakes, vault=vault, context_chars=5_000)
    result = graph.invoke(initial_state(TASK, [FAILURE_MODES]))
    assert sum(len(note["content"]) for note in result["vault_context"]) <= 5_000
    assert graph_fakes["critic"].calls[0][1]["vault_notes"] == result["vault_context"]
    # Whole evidence items are dropped, never cut, and those answering a question stay first.
    assert result["evidence"][0] == finding()
    assert 1 < len(result["evidence"]) < 6
    assert result["research_skipped"] is True


def test_case_08_a_gigantic_file_is_not_read_whole(vault):
    put(vault, "AGENTS.md", "x" * (MAX_FILE_CHARS + 10))
    (note,) = VaultReader(vault).notes("agents")
    assert len(note.body) == MAX_FILE_CHARS


def test_small_budget_and_invalid_budget(vault):
    put(vault, "AGENTS.md", "agents " * 100)
    (note,) = VaultReader(vault, max_chars=5).load_context(TASK)
    assert len(note["content"]) <= 5
    with pytest.raises(ValueError):
        VaultReader(vault, max_chars=0)


# --- Case 9: forbidden characters and path traversal ----------------------

BAD_TITLES = ["../../escape the vault", "..\\..\\escape", *(f"A title with {c} inside" for c in '/:*?"<>|'), "line\nbreak in it"]


@pytest.mark.parametrize("title", BAD_TITLES)
def test_case_09_bad_titles_are_rejected_by_the_schema(vault, title):
    errors = TECHNICAL_ARTICLE.validate_draft(draft_with(title=title))
    assert any(error.startswith("title:") for error in errors)
    result, _ = run(vault=vault, drafts=(draft_with(title=title), VALID_DRAFT))
    assert steps(result)[2]["next"] == G
    assert files(vault) == [f"wiki/{NOTE}"]


@pytest.mark.parametrize("title", [*BAD_TITLES, "/etc/passwd", "..", ".", "", ".hidden", "a\x00b", "長" * 300])
def test_case_09_writer_sanitizes_titles_and_stays_inside_the_vault(tmp_path, vault, title):
    save(vault, title)
    VaultWriter(vault).log_failure(title, {}, "Body\n")
    for folder in ("wiki", "mistakes"):
        (name,) = files(vault, folder)
        assert not set(name) & set('/\\:*?"<>|\n\x00')
        assert not name.startswith(".")
    outside = [p for p in tmp_path.rglob("*") if p.is_file() and not p.is_relative_to(vault)]
    assert outside == []


def test_case_09_symlinked_wiki_folder_cannot_escape(tmp_path, vault):
    outside = tmp_path / "outside"
    outside.mkdir()
    (vault / "wiki").symlink_to(outside)
    with pytest.raises(VaultError):
        save(vault)
    assert run(vault=vault)[0]["outcome"] == "ESCALATE_HUMAN"
    assert list(outside.iterdir()) == []


def test_index_update_refuses_a_wiki_folder_that_leads_outside(tmp_path, vault):
    outside = tmp_path / "outside"
    index = put(outside, "index.md", "Not part of the vault\n")
    (vault / "wiki").symlink_to(outside)
    with pytest.raises(VaultError, match="leads outside the vault"):
        VaultWriter(vault).update_index()
    assert list(outside.iterdir()) == [index]
    assert index.read_text(encoding="utf-8") == "Not part of the vault\n"


def test_failure_logs_behind_a_symlinked_mistakes_folder_are_not_evidence(vault):
    put(vault, "logs/failure.md", "What went wrong.")
    put(vault, "notes/fact.md", "A fact.")
    (vault / "mistakes").symlink_to(vault / "logs")
    reader = VaultReader(vault)
    assert not reader.has_source("mistakes/failure.md", topic=TASK)
    assert not reader.has_source("logs/failure.md", topic=TASK)
    assert reader.has_source("notes/fact.md", topic=TASK)


def test_reader_ignores_files_linked_from_outside(tmp_path, vault):
    secret = put(tmp_path, "secret.md", "secret")
    (vault / "playbooks").mkdir()
    (vault / "playbooks/link.md").symlink_to(secret)
    (vault / "AGENTS.md").symlink_to(secret)
    assert VaultReader(vault).load_context(TASK) == []


# --- Case 10: duplicate files ---------------------------------------------


def test_case_10_existing_note_is_never_overwritten(vault):
    original = put(vault, f"wiki/{NOTE}", "Written by a human.\n")
    result, _ = run(vault=vault)
    assert original.read_text(encoding="utf-8") == "Written by a human.\n"
    second = f"{VALID_DRAFT['title']}-2.md"
    assert result["saved_note"] == f"wiki/{second}"
    assert files(vault, "wiki") == sorted([NOTE, second])


def test_case_10_suffixes_keep_counting(vault):
    paths = [save(vault, "Note", f"Body {n}\n") for n in range(3)]
    assert paths == ["wiki/Note.md", "wiki/Note-2.md", "wiki/Note-3.md"]
    logs = [VaultWriter(vault).log_failure("Log", {}, "same\n") for _ in range(2)]
    assert len(set(logs)) == 2


def test_case_10_the_same_note_is_not_saved_twice(vault):
    first = save(vault, "Note", "Body\n", created="2026-12-01")
    assert save(vault, "Note", "Body\n", created="2026-12-02") == first
    assert files(vault, "wiki") == ["Note.md"]


def test_case_10_a_file_created_in_between_is_not_overwritten(vault, monkeypatch):
    """Creation itself is exclusive, so a race with Obsidian cannot lose a note."""
    real = os.link

    def racing(source, target, **kwargs):
        if not os.path.exists(target) and str(target).endswith("Note.md"):
            put(vault, "wiki/Note.md", "Someone else was faster.\n")
        return real(source, target, **kwargs)

    monkeypatch.setattr(os, "link", racing)
    assert save(vault) == "wiki/Note-2.md"
    assert (vault / "wiki/Note.md").read_text(encoding="utf-8") == "Someone else was faster.\n"
    assert files(vault, "wiki") == ["Note-2.md", "Note.md"]


def test_writing_works_without_hard_links(vault, monkeypatch):
    def unsupported(*args, **kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", unsupported)
    assert [save(vault, body=f"{n}\n") for n in range(2)] == ["wiki/Note.md", "wiki/Note-2.md"]
    assert files(vault, "wiki") == ["Note-2.md", "Note.md"]


def test_a_note_titled_index_does_not_take_the_index(vault):
    assert save(vault, "Index") == "wiki/Index-2.md"


# --- Case 11: unverified data ---------------------------------------------


@pytest.mark.parametrize("review", [FIX, RESEARCH, ESCALATE], ids=lambda review: review.verdict)
def test_case_11_write_node_creates_no_wiki_file_without_pass(vault, review):
    state = {
        **initial_state(TASK, [FAILURE_MODES]),
        "draft": VALID_DRAFT,
        "evidence": [finding()],
        "schema_valid": True,
        "critic_review": review.model_dump(),
    }
    update = obsidian_write_node(state, writer=VaultWriter(vault))
    assert not (vault / "wiki").exists()
    assert len(files(vault, "mistakes")) == 1
    assert update["needs_human_review"] is True
    assert update["saved_note"] is None


def test_case_11_pass_without_schema_validation_is_not_written(vault):
    state = {**initial_state(TASK), "draft": VALID_DRAFT, "critic_review": PASS.model_dump()}
    assert obsidian_write_node(state, writer=VaultWriter(vault))["needs_human_review"] is True
    assert not (vault / "wiki").exists()


@pytest.mark.parametrize("review", [FIX, ESCALATE], ids=lambda review: review.verdict)
def test_case_11_graph_creates_no_wiki_file_without_pass(vault, review):
    run(vault=vault, reviews=(review,))
    assert not (vault / "wiki").exists()


@pytest.mark.parametrize(
    "approval",
    [
        {"schema_valid": False, "verdict": "PASS"},
        {"schema_valid": True, "verdict": "RETRY_GENERATE"},
        {"schema_valid": True, "verdict": "ESCALATE_HUMAN"},
        {"schema_valid": True, "verdict": None},
    ],
)
def test_case_11_writer_itself_refuses_unverified_notes(vault, approval):
    with pytest.raises(UnverifiedWriteError):
        VaultWriter(vault).write_note("Note", {}, "Body\n", **approval)
    assert files(vault) == []


# --- Provenance of wiki notes ---------------------------------------------


def approved_state(**changes):
    return {
        **initial_state(TASK, [FAILURE_MODES]),
        "draft": VALID_DRAFT,
        "evidence": [finding()],
        "schema_valid": True,
        "critic_review": PASS.model_dump(),
        **changes,
    }


def test_write_node_records_provenance_with_the_states_run_id(vault):
    state = approved_state(run_id="run-42")
    saved = obsidian_write_node(state, writer=VaultWriter(vault))["saved_note"]
    assert_provenance(vault / saved, "run-42")


@pytest.mark.parametrize("missing", [None, "", "  "])
def test_write_node_generates_a_run_id_when_the_state_has_none(vault, missing):
    state = approved_state(run_id=missing)
    if missing is None:
        del state["run_id"]
    saved = obsidian_write_node(state, writer=VaultWriter(vault))["saved_note"]
    run_id = frontmatter(vault / saved)["source_run_id"]
    assert str(UUID(run_id)) == run_id
    assert_provenance(vault / saved, run_id)


def test_writer_adds_provenance_itself_and_callers_cannot_forge_it(vault):
    forged = {"critic_verdict": "RETRY_GENERATE", "reviewed_at": "yesterday", "source_run_id": "forged"}
    path = VaultWriter(vault).write_note("Note", forged, "Body\n", **APPROVED, run_id="real")
    assert_provenance(vault / path, "real")
    bare = vault / save(vault, "Bare")
    assert_provenance(bare, str(UUID(frontmatter(bare)["source_run_id"])))


def test_run_id_is_unique_per_run_and_can_be_chosen():
    first, second = initial_state(TASK)["run_id"], initial_state(TASK)["run_id"]
    assert UUID(first) != UUID(second)
    assert initial_state(TASK, run_id="run-42")["run_id"] == "run-42"


@pytest.mark.parametrize("given", [True, False], ids=["given", "absent"])
def test_run_id_is_stable_across_the_whole_run(vault, given):
    state = initial_state(TASK, [FAILURE_MODES])
    expected = state["run_id"]
    if not given:
        del state["run_id"]
    fakes = {"researcher": Script(*FULL_RESEARCH), "generator": Script(VALID_DRAFT), "critic": Script(FIX, PASS)}
    result = build_graph(**fakes, vault=vault).invoke(state)
    seen = {call[0][0]["run_id"] for name in ("researcher", "generator") for call in fakes[name].calls}
    assert len(fakes["generator"].calls) == 2
    assert seen == {result["run_id"]}
    assert UUID(result["run_id"])
    if given:
        assert result["run_id"] == expected
    assert_provenance(vault / result["saved_note"], result["run_id"])


def test_a_later_run_with_the_same_content_keeps_the_first_note(vault):
    paths = [
        VaultWriter(vault).write_note("Note", {}, "Body\n", **APPROVED, run_id=run_id) for run_id in ("one", "two")
    ]
    assert paths == ["wiki/Note.md"] * 2
    assert_provenance(vault / "wiki/Note.md", "one")


def test_an_older_note_without_provenance_does_not_count_as_saved(vault):
    put(vault, "wiki/Note.md", "---\ncritic_verdict: PASS\n---\nBody\n")
    path = save(vault)
    assert path == "wiki/Note-2.md"
    assert_provenance(vault / path, frontmatter(vault / path)["source_run_id"])


# --- Context --------------------------------------------------------------


def test_context_covers_every_folder_and_leaves_out_unrelated_notes(vault):
    put(vault, "AGENTS.md", "House rules")
    put(vault, "playbooks/style.md", "Style")
    put(vault, "mistakes/old.md", f"---\ntopic: {TASK}\n---\nForgot the cap")
    put(vault, "mistakes/other.md", "Burnt the soup")
    put(vault, "wiki/related.md", "Notes that explain bounded retries in depth")
    put(vault, "wiki/soup.md", "Soup recipe")
    put(vault, "wiki/.trash/gone.md", "explain bounded retries")
    seed(vault, finding())
    paths = [note["path"] for note in VaultReader(vault).load_context(TASK)]
    assert paths == [
        "wiki/Seeded.md",
        "AGENTS.md",
        "playbooks/style.md",
        "mistakes/old.md",
        "mistakes/other.md",
        "wiki/related.md",
    ]


def test_search_matches_japanese_without_spaces(vault):
    put(vault, "wiki/a.md", "このノートは再試行の上限を扱う")
    put(vault, "wiki/b.md", "味噌汁の作り方")
    assert [note["path"] for note in VaultReader(vault).load_context("再試行の上限")] == ["wiki/a.md"]


def test_recent_reel_script_rank_applied_when_note_already_in_context(vault):
    """Topic-matched recent scripts must still get recent_reel_script_rank for the critic."""
    topic = "急に振られる会議リール"
    path = put(
        vault,
        "wiki/prior-reel.md",
        f"---\ntopic: {topic}\ntags:\n  - canpitch-reel-script\n---\n# prior reel\n",
    )
    import time

    os.utime(path, (time.time(), time.time()))
    (item,) = VaultReader(vault).load_context(topic, recent_wiki_count=3)
    assert item["path"] == "wiki/prior-reel.md"
    assert item["recent_reel_script_rank"] == "1"


def test_mistakes_guardrails_load_even_when_topic_scores_low_relevance(vault):
    """E2E: guardrail notes must not be dropped by wiki-style relevance filtering."""
    topic = "英語会議でYesと言ってしまった主人公の心の声リール"
    put(
        vault,
        "mistakes/canpitch-reel-guardrails.md",
        "---\ntopic: canpitch_reel\n---\n"
        "Never offer live meeting practice in the app. No clickbait hooks.\n",
    )
    put(vault, "wiki/unrelated.md", "味噌汁と豆腐の組み合わせについて")
    paths = [note["path"] for note in VaultReader(vault).load_context(topic)]
    assert "mistakes/canpitch-reel-guardrails.md" in paths
    assert "wiki/unrelated.md" not in paths


def _reel_script_note(body: str) -> str:
    return "---\ntags:\n  - canpitch-reel-script\n  - llm-wiki\n---\n" + body


def test_default_budget_fits_canpitch_playbooks_guardrails_and_recent_scripts(vault):
    """Default 24k budget loads dense canpitch craft notes and three reel scripts without trimming."""
    assert DEFAULT_MAX_CHARS == 24_000
    per_note_cap = max(DEFAULT_MAX_CHARS // 3, 1)
    assert per_note_cap == 8_000

    topic = "無関係なお題だけど craft を読み込む"
    bodies = {
        "playbooks/canpitch-winning-structures.md": "w" * 3_000,
        "playbooks/canpitch-script-craft.md": "c" * 3_000,
        "mistakes/canpitch-reel-guardrails.md": "g" * 2_500,
        "AGENTS.md": "a" * 1_000,
    }
    for path, body in bodies.items():
        yaml_meta = ""
        if path.startswith("mistakes/"):
            yaml_meta = "---\ntopic: canpitch_reel\n---\n"
        elif path.startswith("playbooks/"):
            yaml_meta = "---\ntopic: canpitch\n---\n"
        put(vault, path, yaml_meta + body)

    import time

    base = time.time()
    script_paths = []
    for index in range(3):
        path = put(vault, f"wiki/reel-saved-{index}.md", _reel_script_note("r" * 2_500))
        script_paths.append(path)
        os.utime(path, (base + index, base + index))

    context = VaultReader(vault).load_context(topic, recent_wiki_count=3)
    by_path = {item["path"]: item["content"] for item in context}

    assert set(bodies) <= set(by_path)
    for path, body in bodies.items():
        assert by_path[path] == body
        assert "[trimmed]" not in by_path[path]
        assert len(by_path[path]) <= per_note_cap

    for index in range(3):
        path = f"wiki/reel-saved-{2 - index}.md"
        assert by_path[path] == "r" * 2_500
        assert "[trimmed]" not in by_path[path]

    assert sum(len(item["content"]) for item in context) == sum(map(len, bodies.values())) + 3 * 2_500


def test_recent_wiki_scripts_append_after_priority_pass(vault, tmp_path):
    """Newest wiki scripts surface even when topic relevance is zero, after mistakes/agents."""
    topic = "全く無関係なお題キーワードだけ"
    put(vault, "wiki/index.md", "# index\n")
    put(vault, "wiki/voc-bank.md", "VOC reference updated today\n")
    old = put(vault, "wiki/reel-old.md", _reel_script_note("OLD script body for reel one\n"))
    mid = put(vault, "wiki/reel-mid.md", _reel_script_note("MID script body for reel two\n"))
    new = put(vault, "wiki/reel-new.md", _reel_script_note("NEW script body for reel three\n"))
    latest = put(vault, "wiki/reel-latest.md", _reel_script_note("LATEST script body for reel four\n"))

    import time

    base = time.time()
    for path, offset in (
        (vault / "wiki/voc-bank.md", 10),
        (old, 0),
        (mid, 1),
        (new, 2),
        (latest, 3),
    ):
        os.utime(path, (base + offset, base + offset))
    put(
        vault,
        "mistakes/canpitch-reel-guardrails.md",
        "---\ntopic: canpitch_reel\n---\nGuardrail note.\n",
    )
    context = VaultReader(vault, max_chars=2_000).load_context(topic, recent_wiki_count=3)
    paths = [note["path"] for note in context]
    assert "wiki/index.md" not in paths
    assert "wiki/voc-bank.md" not in paths
    assert "mistakes/canpitch-reel-guardrails.md" in paths
    recent = [p for p in paths if p.startswith("wiki/reel-")]
    assert recent == ["wiki/reel-latest.md", "wiki/reel-new.md", "wiki/reel-mid.md"]
    ranked = {
        note["path"]: note["recent_reel_script_rank"]
        for note in context
        if "recent_reel_script_rank" in note
    }
    assert ranked == {
        "wiki/reel-latest.md": "1",
        "wiki/reel-new.md": "2",
        "wiki/reel-mid.md": "3",
    }


def test_mistakes_guardrails_survive_tight_budget_behind_failure_logs(vault):
    topic = "英語会議でYesと言ってしまった主人公の心の声リール"
    put(vault, "mistakes/aaa-failure-log.md", f"---\ntopic: {TASK}\n---\n" + ("failure " * 200))
    put(
        vault,
        "mistakes/canpitch-reel-guardrails.md",
        "---\ntopic: canpitch_reel\n---\nGuardrail: no live meeting practice offers.\n",
    )
    paths = [note["path"] for note in VaultReader(vault, max_chars=80).load_context(topic)]
    assert "mistakes/canpitch-reel-guardrails.md" in paths


def test_failure_log_is_context_for_the_next_run_but_never_evidence(vault):
    first, _ = run(vault=vault, reviews=(ESCALATE,))
    second, fakes = run(vault=vault)
    assert first["failure_log"] in [note["path"] for note in second["vault_context"]]
    assert len(fakes["researcher"].calls) == 1
    cited = finding(COST, source=first["failure_log"])
    third, _ = run(vault=vault, researches=(research("n", cited),), max_retries=0, requirements=(COST,))
    assert cited not in third["evidence"]
    assert "rejected 1" in steps(third)[0]["detail"]


# --- Reuse ----------------------------------------------------------------


def test_wiki_hit_passes_the_evidence_on(vault):
    seed(vault, finding())
    result, fakes = run(vault=vault)
    assert result["wiki_result"]["status"] == "hit"
    assert "wiki hit" in result["history"][0]["detail"]
    assert result["evidence"] == [finding()]
    assert fakes["critic"].calls[0][1]["evidence"] == [finding()]
    assert result["needs_human_review"] is False


def test_wiki_gap_researches_only_the_gap_and_the_next_run_hits(vault):
    seeded = seed(vault, finding())
    before = seeded.read_bytes()
    requirements = (FAILURE_MODES, COST)
    cost_only = (research("cost notes", COST_FINDING),)
    result, fakes = run(vault=vault, requirements=requirements, researches=cost_only)

    assert [e["node"] for e in result["history"]] == [LOAD, R, G, V, C, WRITE]
    assert result["wiki_result"]["status"] == "partial"
    assert COST in result["history"][0]["detail"]
    (call,) = fakes["researcher"].calls
    assert call[0][0]["research_gaps"] == [COST]
    assert result["research_gaps"] == []
    assert result["research_skipped"] is False
    assert result["evidence"] == [finding(), COST_FINDING]

    assert seeded.read_bytes() == before
    note = vault / "wiki" / NOTE
    meta = frontmatter(note)
    assert meta["title"] == VALID_DRAFT["title"]
    assert meta["topic"] == TASK
    assert meta["created"] == VALID_DRAFT["created"]
    assert meta["sources"] == [EVIDENCE["source"], COST_FINDING["source"]]
    assert meta["wikilinks"] == ["[[Retry policy]]"]
    assert meta["evidence"] == [finding(), COST_FINDING]
    assert {"langgraph", "llm-wiki", "technical-article-brief"} <= set(meta["tags"])
    body = note.read_text(encoding="utf-8")
    assert VALID_DRAFT["sections"][1]["heading"] in body
    assert "[[Retry policy]]" in body and "[[index]]" in body
    assert f"({COST_FINDING['source']})" in body
    index = (vault / "wiki/index.md").read_text(encoding="utf-8")
    assert f"[[{VALID_DRAFT['title']}]]" in index
    assert "2 evidence" in index

    second, fakes = run(vault=vault, requirements=requirements)
    assert [e["node"] for e in second["history"]] == [LOAD, G, V, C, WRITE]
    assert fakes["researcher"].calls == []
    assert second["evidence"] == [finding(), COST_FINDING]  # the copy in the older note is merged


def test_empty_vault_is_a_miss_and_gets_a_new_note(vault):
    result, _ = run(vault=vault)
    assert result["wiki_result"]["status"] == "miss"
    assert frontmatter(vault / "wiki" / NOTE)["evidence"] == [finding()]
    assert run(vault=vault)[0]["research_skipped"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"gap": FAILURE_MODES, "claim": "Unsourced"},
        finding(source="somebody said so"),
        finding(claim="It is probably fine"),
        finding(source="missing-note.md"),
        finding(source="x" * 5000 + ".md"),
        finding("Something nobody asked for"),
    ],
    ids=["missing fields", "bad source", "speculative", "nonexistent path", "overlong path", "outside the gaps"],
)
def test_unusable_research_is_neither_written_nor_used(vault, bad):
    result, _ = run(vault=vault, researches=(research("notes", bad),), max_retries=0)
    assert not (vault / "wiki").exists()
    assert result["evidence"] == []
    assert "rejected 1" in steps(result)[0]["detail"]
    assert FAILURE_MODES in steps(result)[0]["detail"]
    assert result["needs_human_review"] is True


def test_rejected_wiki_content_is_researched_not_reused(vault):
    seed(vault, finding())
    result, fakes = run(vault=vault, reviews=(RESEARCH, PASS), researches=(research("n", COST_FINDING),))
    assert [e["node"] for e in result["history"]] == [LOAD, G, V, C, R, G, V, C, WRITE]
    assert fakes["researcher"].calls[0][0][0]["research_gaps"] == [COST]
    assert result["research_skipped"] is False
    assert frontmatter(vault / "wiki" / NOTE)["evidence"] == [finding(), COST_FINDING]


def test_note_without_usable_evidence_is_not_a_hit(vault):
    note = seed(vault, {**finding(), "source": ""})
    before = note.read_bytes()
    result, _ = run(vault=vault)
    assert result["wiki_result"]["gaps"] == [FAILURE_MODES]
    assert note.read_bytes() == before


def test_a_topics_own_notes_cannot_be_its_evidence(vault):
    seed(vault, finding(source="wiki/Seeded.md"))
    assert run(vault=vault)[0]["wiki_result"]["status"] == "miss"


def test_another_note_in_the_vault_can_be_evidence(vault):
    put(vault, "wiki/Limits.md", "The limit is 25.")
    seed(vault, finding(source="wiki/Limits.md#Top"))
    assert run(vault=vault, max_retries=0)[0]["wiki_result"]["status"] == "hit"


HAND_WRITTEN = f"""---
aliases: [explain  BOUNDED retries]
owner: Kai
reviewed: 2026-11-30
evidence:
- gap: {FAILURE_MODES.lower()}
  claim: {EVIDENCE["claim"]}
  source: {EVIDENCE["source"]}
  excerpt_or_fact: {EVIDENCE["excerpt_or_fact"]}
  verified_at: 2026-12-01
---
See [[Other note|other]].
"""


def test_hand_written_note_matches_by_alias_with_unquoted_dates(vault):
    put(vault, "wiki/Retries.md", HAND_WRITTEN)
    (note,) = VaultReader(vault).find(TASK)
    assert note.links == ["Other note"]
    assert run(vault=vault)[0]["research_skipped"] is True
    assert (vault / "wiki/Retries.md").read_text(encoding="utf-8") == HAND_WRITTEN


def test_newer_verification_replaces_the_older_one(vault):
    seed(vault, finding(verified_at="2026-12-05"), name="a")
    seed(vault, finding(verified_at="2026-11-01"), name="b")
    assert run(vault=vault)[0]["evidence"] == [finding(verified_at="2026-12-05")]


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("20260101", "2026-12-05"),
        ("2026-12-05T23:00:00+09:00", "2026-12-05T20:00:00Z"),
        ("2026-12-04", "2026-12-05T10:00:00+09:00"),
        ("2026-12-05", "2026-12-05T10:00:00Z"),
    ],
    ids=["compact date", "offsets", "date and offset time", "same day"],
)
@pytest.mark.parametrize("newer_first", [True, False])
def test_verification_dates_are_compared_as_dates(older, newer, newer_first):
    findings = [Finding.model_validate(finding(verified_at=value)) for value in (older, newer)]
    if newer_first:
        findings.reverse()
    assert [item.verified_at for item in _merge(findings)] == [newer]


def test_evidence_that_does_not_fit_does_not_hide_what_comes_after():
    def item(name, size, gap=FAILURE_MODES):
        return Finding.model_validate(finding(gap, claim=name, excerpt_or_fact="x" * size))

    small, huge, later, last = item("a", 10, "other"), item("b", 5000), item("c", 10), item("d", 10, "other")
    budget = sum(sum(map(len, kept.model_dump().values())) for kept in (later, small, last))
    # Answers to a question still come first, and the order is otherwise unchanged.
    assert _fit([small, huge, later, last], [FAILURE_MODES], budget) == [later, small, last]
    assert _fit([small, huge, later, last], [FAILURE_MODES], budget - 1) == [later, small]


def test_research_questions_and_topic_separate_facts_from_style_rules(vault):
    graph = build_graph(
        researcher=Script(*FULL_RESEARCH),
        generator=Script(VALID_DRAFT),
        critic=Script(PASS),
        vault=vault,
    )
    shared = {"research_questions": [FAILURE_MODES]}
    first = graph.invoke(initial_state("Draft A", ["Under 500 words"], topic="retries", **shared))
    assert first["research_gaps"] == []
    second = graph.invoke(initial_state("Draft B", ["Friendly tone"], topic="Retries", **shared))
    assert second["research_skipped"] is True


# --- Index and rendering --------------------------------------------------


def test_index_keeps_manual_text_and_lists_each_note_once(vault):
    run(vault=vault)
    index = vault / "wiki/index.md"
    index.write_text("Manual intro\n\n" + index.read_text(encoding="utf-8"), encoding="utf-8")
    save(vault, "別の話題", evidence=[finding()])
    VaultWriter(vault).update_index()
    text = index.read_text(encoding="utf-8")
    assert text.startswith("Manual intro")
    assert text.count(f"[[{VALID_DRAFT['title']}]]") == 1
    assert "[[別の話題]]" in text


def test_index_failure_does_not_undo_a_saved_note(vault):
    (vault / "wiki/index.md").mkdir(parents=True)
    result, _ = run(vault=vault)
    assert result["outcome"] == "PASS"
    assert result["saved_note"] == f"wiki/{NOTE}"
    assert "index" in result["history"][-1]["detail"]


def test_saved_frontmatter_survives_awkward_text(vault):
    tricky = 'colon: "quote" # hash\n---\nfake: true'
    path = vault / save(vault, topic=tricky)
    header = path.read_text(encoding="utf-8").split("\n---\n")[0].removeprefix("---\n")
    assert yaml.safe_load(header)["topic"] == tricky
    assert VaultReader(vault).find(tricky)[0].body == "Body\n"
