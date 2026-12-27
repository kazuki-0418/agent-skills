"""Graph nodes. Each takes injectable dependencies and returns a partial state update.

Nodes decide the route and record it, because LangGraph edge functions cannot
write state. ``_send_back`` is the only way to loop, and it enforces max_retries.
Only ``obsidian_write_node`` writes to the vault.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Protocol

from pydantic import ValidationError

from integrations.obsidian import VaultError, VaultReader, VaultWriter
from integrations.obsidian.common import rendering_problem

from ._critic import (
    DEFAULT_SPECULATIVE_WORDS,
    CriticError,
    CriticReview,
    CriticReviewer,
    consume_cli_metadata,
    find_speculation,
    parse_review,
)
from .defaults import ClaudeCodeGenerator, ClaudeCodeResearcher
from .notes import compose_failure, compose_note
from .schemas import TECHNICAL_ARTICLE, DomainSpec, Finding, ResearchResult, is_url, normalize
from .state import DEFAULT_MAX_RETRIES, Failure, Outcome, Route, WikiResult, WorkflowState, ensure_run_id

# Reads state["research_gaps"] and answers only those. A dict of the same shape also works.
Researcher = Callable[[WorkflowState, DomainSpec], ResearchResult | dict[str, Any]]
Generator = Callable[[WorkflowState, DomainSpec], Any]

# An unusable critic answer says nothing about the draft, so asking again does not use up a retry.
CRITIC_ATTEMPTS = 2


class ResearchError(RuntimeError):
    """The researcher returned something that is not a research result."""


class Critic(Protocol):
    """Receives only the review material, not the state, so generator context cannot leak in."""

    def __call__(
        self,
        *,
        requirements: Sequence[str],
        research_context: str,
        evidence: Sequence[Any],
        draft: Any,
        domain_criteria: Sequence[str],
        vault_notes: Sequence[Mapping[str, str]],
        pre_production_brief: Mapping[str, Any] | None = None,
    ) -> CriticReview: ...


def _filter_vault_context(
    notes: Sequence[Mapping[str, str]], allowed_kinds: tuple[str, ...] | None
) -> list[Mapping[str, str]]:
    """Return vault notes for one node. ``None`` keeps every kind (backward compatible)."""
    if allowed_kinds is None:
        return list(notes)
    allowed = set(allowed_kinds)
    return [note for note in notes if note.get("kind") in allowed]


def _brief_gate(state: WorkflowState, domain: DomainSpec, node: str) -> dict[str, Any] | None:
    """Block generate when a domain requires a valid structured brief."""
    if domain.brief_model is None:
        return None
    raw = state.get("pre_production_brief")
    if raw is None:
        return _escalate(
            state,
            node,
            f"{domain.name} requires pre_production_brief before generation",
        )
    try:
        domain.brief_model.model_validate(raw)
    except ValidationError as exc:
        return _escalate(state, node, f"invalid pre_production_brief: {_describe(exc)}")
    return None


def _go(state: WorkflowState, node: str, target: Route, detail: str, **update: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "node": node,
        "next": target,
        "retry_count": update.get("retry_count", state.get("retry_count", 0)),
        "detail": detail,
    }
    if cli_meta := consume_cli_metadata():
        for key in ("usage", "total_cost_usd", "duration_ms"):
            if key in cli_meta:
                event[key] = cli_meta[key]
    return {**update, "next_node": target, "history": [event]}


def _escalate(
    state: WorkflowState,
    node: str,
    reason: str,
    *,
    outcome: Outcome = "ESCALATE_HUMAN",
    missing: Sequence[str] = (),
    **update: Any,
) -> dict[str, Any]:
    return _go(
        state,
        node,
        "obsidian_write_node",
        reason,
        needs_human_review=True,
        human_review_reason=reason,
        outcome=outcome,
        failures=[Failure(status=outcome, node=node, reason=reason, missing=list(missing))],
        **update,
    )


def _send_back(
    state: WorkflowState, node: str, target: Route, reason: str, *, missing: Sequence[str] = (), **update: Any
) -> dict[str, Any]:
    retries = state.get("retry_count", 0)
    limit = state.get("max_retries", DEFAULT_MAX_RETRIES)
    if retries >= limit:
        reason = f"max_retries ({limit}) reached. Last problem: {reason}"
        return _escalate(state, node, reason, outcome="MAX_RETRIES", missing=missing, **update)
    if target == "research_node":
        # Logged when the run ends, whether or not the retry succeeds.
        update["failures"] = [Failure(status="RETRY_RESEARCH", node=node, reason=reason, missing=list(missing))]
    return _go(state, node, target, reason, retry_count=retries + 1, **update)


def _describe(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'evidence'}: {e['msg']}" for e in exc.errors())


def _screen(
    items: Iterable[Any],
    *,
    domain: DomainSpec,
    reader: VaultReader | None,
    topic: str,
    gaps: Sequence[str] | None = None,
) -> tuple[list[Finding], list[str]]:
    """Split raw evidence into usable findings and reasons for rejecting the rest."""
    accepted, rejected = [], []
    allowed = None if gaps is None else set(map(normalize, gaps))
    for item in items:
        try:
            finding = Finding.model_validate(item)
        except ValidationError as exc:
            rejected.append(_describe(exc))
            continue
        # A domain may empty the list for its drafts. Evidence claims state facts in every domain.
        words = domain.draft_model.speculative_words or DEFAULT_SPECULATIVE_WORDS
        if find_speculation(finding.claim, words):
            rejected.append(f'speculative claim "{finding.claim}"')
        elif not is_url(finding.source) and not (reader and reader.has_source(finding.source, topic=topic)):
            rejected.append(f"{finding.source[:200]} is not another note in the vault")
        elif allowed is not None and normalize(finding.gap) not in allowed:
            rejected.append(f'"{finding.gap}" is not one of the requested gaps')
        else:
            accepted.append(finding)
    return accepted, rejected


def _merge(findings: Iterable[Finding]) -> list[Finding]:
    """Drop repeats of the same gap, source and excerpt, keeping the latest verification."""
    merged: dict[tuple[str, str, str], Finding] = {}
    for finding in findings:
        known = merged.get(finding.key)
        if known is None or _verified_on(finding) >= _verified_on(known):
            merged[finding.key] = finding
    return list(merged.values())


def _verified_on(finding: Finding) -> datetime:
    """``verified_at`` as a moment in time. A value without an offset is read as UTC."""
    moment = datetime.fromisoformat(finding.verified_at)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _fit(findings: Sequence[Finding], questions: Sequence[str], budget: int) -> list[Finding]:
    """Keep every whole item that still fits, those that answer a question first."""
    wanted = set(map(normalize, questions))
    kept = []
    for finding in sorted(findings, key=lambda finding: normalize(finding.gap) not in wanted):
        size = sum(map(len, finding.model_dump().values()))
        if size <= budget:
            budget -= size
            kept.append(finding)
    return kept


def _uncovered(questions: Sequence[str], findings: Iterable[Finding]) -> list[str]:
    covered = {normalize(finding.gap) for finding in findings}
    return [question for question in questions if normalize(question) not in covered]


def _rejection_note(rejected: Sequence[str]) -> str:
    return f"; rejected {len(rejected)}: {' | '.join(rejected)}" if rejected else ""


def obsidian_load_node(
    state: WorkflowState,
    *,
    reader: VaultReader | None = None,
    writer: VaultWriter | None = None,
    domain: DomainSpec = TECHNICAL_ARTICLE,
) -> dict[str, Any]:
    """Load background, reuse evidenced wiki facts, and name exactly what is missing.

    Runs once per run. A RETRY_RESEARCH goes straight to research_node with its own
    gaps, so wiki content that was just judged insufficient cannot answer again.
    An unusable vault, including a read-only one, ends the run before any LLM call.
    A state built without a run_id gets one here, so every later node sees the same id.
    """
    node = "obsidian_load_node"
    run_id = ensure_run_id(state.get("run_id"))
    topic, questions = state["topic"], state["research_questions"]
    notes, context, findings, rejected = [], [], [], []
    try:
        if writer:
            writer.check()
        if reader:
            reader.check()
            notes = reader.find(topic)
            recent_wiki = 3 if domain.brief_model is not None else 0
            context = reader.load_context(topic, questions, recent_wiki_count=recent_wiki)
            items = (item for note in notes for item in note.evidence)
            findings, rejected = _screen(items, domain=domain, reader=reader, topic=topic)
            findings = _merge(findings)
    except (VaultError, OSError) as exc:
        return _escalate(state, node, f"vault error: {exc}", vault_error=str(exc), run_id=run_id)

    total = len(findings)
    if reader:
        findings = _fit(findings, questions, reader.max_chars)
    gaps = _uncovered(questions, findings)
    covered = [question for question in questions if question not in gaps]
    result = WikiResult(
        status="hit" if not gaps else "partial" if covered else "miss",
        notes=[note.path for note in notes],
        covered=covered,
        gaps=gaps,
    )
    update = {
        "run_id": run_id,
        "wiki_result": result,
        "vault_context": context,
        "evidence": [finding.model_dump() for finding in findings],
        "research_gaps": gaps,
        "research_skipped": not gaps,
    }
    extra = f"; {total - len(findings)} evidence item(s) over budget" if total > len(findings) else ""
    extra += _rejection_note(rejected)
    if not gaps:
        detail = f"wiki hit: {len(findings)} evidence item(s) from {', '.join(result['notes'])}; research skipped"
        return _go(state, node, "generate_node", detail + extra, **update)
    detail = f"wiki {result['status']}: gaps to research: {'; '.join(gaps)}"
    return _go(state, node, "research_node", detail + extra, **update)


def research_node(
    state: WorkflowState,
    *,
    researcher: Researcher | None = None,
    reader: VaultReader | None = None,
    domain: DomainSpec = TECHNICAL_ARTICLE,
) -> dict[str, Any]:
    """Research the current gaps only. What comes back with evidence is held in state, not saved."""
    topic, gaps = state["topic"], state["research_gaps"]
    raw = (researcher or ClaudeCodeResearcher())(state, domain)
    if isinstance(raw, ResearchResult):
        raw = raw.model_dump()
    match raw:
        case {"notes": str(notes), "evidence": list(items)}:
            pass
        case _:
            raise ResearchError(f"expected notes and an evidence list, got {str(raw)[:200]!r}")

    # Items are checked one by one, so a bad one does not discard the good ones.
    findings, rejected = _screen(items, domain=domain, reader=reader, topic=topic, gaps=gaps)
    known = map(Finding.model_validate, state.get("evidence", []))
    unanswered = _uncovered(gaps, findings)
    detail = f"research updated: {len(findings)} evidence item(s)"
    if unanswered:
        detail += f"; still without evidence: {'; '.join(unanswered)}"
    return _go(
        state,
        "research_node",
        "generate_node",
        detail + _rejection_note(rejected),
        research_context=notes,
        evidence=[finding.model_dump() for finding in _merge([*known, *findings])],
        research_gaps=unanswered,
        research_skipped=False,
    )


def generate_node(
    state: WorkflowState,
    *,
    generator: Generator | None = None,
    domain: DomainSpec = TECHNICAL_ARTICLE,
) -> dict[str, Any]:
    if blocked := _brief_gate(state, domain, "generate_node"):
        return blocked
    gen_state: WorkflowState = state
    if domain.generator_context_kinds is not None:
        filtered = _filter_vault_context(state.get("vault_context", []), domain.generator_context_kinds)
        gen_state = {**state, "vault_context": filtered}
    draft = (generator or ClaudeCodeGenerator())(gen_state, domain)
    return _go(
        state, "generate_node", "validate_schema_node", "draft generated", draft=draft, schema_valid=False
    )


def _compose(state: WorkflowState, domain: DomainSpec) -> tuple[str, dict[str, Any], str]:
    """Title, frontmatter and body of the note for the current draft."""
    draft = domain.draft_model.model_validate(state.get("draft"))
    findings = [Finding.model_validate(item) for item in state.get("evidence", [])]
    return draft.title, *compose_note(
        draft, topic=state["topic"], findings=findings, domain_name=domain.name
    )


def validate_schema_node(
    state: WorkflowState, *, domain: DomainSpec = TECHNICAL_ARTICLE
) -> dict[str, Any]:
    """Pure code, no LLM. Checks the draft, its evidence, and the note it would be saved as."""
    node = "validate_schema_node"
    collected = [Finding.model_validate(item) for item in state.get("evidence", [])]
    issues = domain.check_draft(
        state.get("draft"), collected, vault_context=state.get("vault_context", [])
    )
    errors = [issue.message for issue in issues]
    unsupported = [issue for issue in issues if issue.needs_research]
    if unsupported:
        gaps = list(dict.fromkeys(gap for issue in unsupported for gap in issue.gaps))
        gaps = gaps or state["research_questions"]
        reason = "RETRY_RESEARCH: " + "; ".join(issue.message for issue in unsupported)
        return _send_back(
            state,
            node,
            "research_node",
            reason,
            missing=gaps,
            validation_errors=errors,
            research_gaps=gaps,
        )
    if not errors:
        _, meta, body = _compose(state, domain)
        if problem := rendering_problem(meta, body):
            errors = [f"note: {problem}"]
    if errors:
        reason = "schema violation: " + "; ".join(errors)
        return _send_back(state, node, "generate_node", reason, validation_errors=errors)
    return _go(state, node, "critic_review_node", "schema valid", validation_errors=[], schema_valid=True)


def _review(critic: Critic, material: dict[str, Any]) -> CriticReview:
    """Ask until the answer is a valid review. Without one, escalate: silence is never a PASS."""
    problem = ""
    for _ in range(CRITIC_ATTEMPTS):
        try:
            return parse_review(critic(**material))
        except (CriticError, ValueError) as exc:  # ValueError covers pydantic and JSON errors
            problem = " ".join(str(exc).split())[:1000]
    return CriticReview(
        verdict="ESCALATE_HUMAN",
        reason=f"The critic gave no valid review in {CRITIC_ATTEMPTS} attempts, so nothing was approved: {problem}",
        missing_requirements=[],
        fix_instructions="",
    )


def critic_review_node(
    state: WorkflowState,
    *,
    critic: Critic | None = None,
    domain: DomainSpec = TECHNICAL_ARTICLE,
) -> dict[str, Any]:
    """Route on the critic's verdict."""
    node = "critic_review_node"
    review = _review(
        critic or CriticReviewer(speculative_words=domain.draft_model.speculative_words),
        {
            "requirements": [f"Task: {state['task']}", *state.get("requirements", [])],
            "research_context": state.get("research_context", ""),
            "evidence": state.get("evidence", []),
            "draft": state.get("draft"),
            "domain_criteria": domain.critic_criteria,
            "vault_notes": _filter_vault_context(
                state.get("vault_context", []), domain.critic_context_kinds
            ),
            "pre_production_brief": state.get("pre_production_brief"),
        },
    )
    update = {"critic_review": review.model_dump()}
    detail = f"{review.verdict}: {review.reason}"
    missing = review.missing_requirements
    match review.verdict:
        case "PASS":
            return _go(state, node, "obsidian_write_node", detail, **update)
        case "RETRY_GENERATE":
            return _send_back(state, node, "generate_node", detail, missing=missing, **update)
        case "RETRY_RESEARCH":
            update["research_gaps"] = missing
            return _send_back(state, node, "research_node", detail, missing=missing, **update)
        case "ESCALATE_HUMAN":
            return _escalate(state, node, detail, missing=missing, **update)


def obsidian_write_node(
    state: WorkflowState,
    *,
    writer: VaultWriter | None = None,
    domain: DomainSpec = TECHNICAL_ARTICLE,
) -> dict[str, Any]:
    """End every run: an approved draft goes to wiki/, everything that went wrong to mistakes/.

    Approval is checked again here and in the writer, so no routing mistake can publish
    an unverified draft.
    """
    node = "obsidian_write_node"
    verdict = (state.get("critic_review") or {}).get("verdict")
    schema_valid = state.get("schema_valid") is True and not state.get("validation_errors")
    failures = list(state.get("failures", []))
    new_failures: list[Failure] = []
    update: dict[str, Any] = {"saved_note": None, "failure_log": None}
    details = []

    def fail(reason: str) -> None:
        new_failures.append(Failure(status="ESCALATE_HUMAN", node=node, reason=reason, missing=[]))
        update.update(needs_human_review=True, human_review_reason=reason, outcome="ESCALATE_HUMAN")
        details.append(reason)

    if not state.get("needs_human_review"):
        if not schema_valid or verdict != "PASS":
            fail(f"reached the end without approval: schema_valid={schema_valid}, critic verdict={verdict}")
        else:
            update["outcome"] = "PASS"
            if writer:
                try:
                    title, meta, body = _compose(state, domain)
                    update["saved_note"] = writer.write_note(
                        title,
                        meta,
                        body,
                        schema_valid=schema_valid,
                        verdict=verdict,
                        run_id=state.get("run_id"),
                    )
                    details.append(f"saved {update['saved_note']}")
                except (VaultError, OSError, ValueError) as exc:
                    fail(f"approved, but the note could not be saved: {exc}")

    if update["saved_note"]:
        try:
            writer.update_index()
        except (VaultError, OSError) as exc:  # the index can be rebuilt, the note is safe
            details.append(str(exc))

    failures += new_failures
    if failures and writer and not state.get("vault_error"):
        try:
            log = compose_failure(state, failures, resolved=update.get("outcome") == "PASS")
            update["failure_log"] = writer.log_failure(*log)
            details.append(f"logged {update['failure_log']}")
        except (VaultError, OSError, ValueError) as exc:
            details.append(f"could not log the failure: {exc}")
    if new_failures:
        update["failures"] = new_failures
    return _go(state, node, "end", "; ".join(details) or "nothing to write", **update)
