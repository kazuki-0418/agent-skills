"""Turn workflow results into Obsidian notes: frontmatter plus a Markdown body."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Any

from integrations.obsidian.common import is_url

from .schemas import DraftModel, Finding
from .state import Failure, WorkflowState

# Shown in the frontmatter or in the evidence section instead.
_NOT_IN_BODY = frozenset({"title", "tags", "created", "wikilinks", "claims", "evidence"})


def _inline(text: str) -> str:
    return " ".join(text.split())


def _source_link(source: str) -> str:
    if is_url(source):
        return f"[source]({source.replace('(', '%28').replace(')', '%29')})"
    path, _, heading = source.partition("#")
    return f"[[{path.removesuffix('.md')}{'#' + heading if heading else ''}]]"


def _evidence_lines(findings: Iterable[Finding]) -> list[str]:
    by_gap: dict[str, list[Finding]] = {}
    for finding in findings:
        by_gap.setdefault(_inline(finding.gap), []).append(finding)
    lines = ["## Evidence", ""]
    for gap, items in by_gap.items():
        lines += [f"### {gap}", ""]
        for item in items:
            lines.append(f"- {_inline(item.claim)} — {_source_link(item.source)}, {item.verified_at}")
            lines.append(f"  > {_inline(item.excerpt_or_fact)}")
        lines.append("")
    return lines


def _field_lines(name: str, value: Any) -> list[str]:
    """Render one draft field without knowing the domain."""
    if value is None or value == [] or value == {}:
        return []
    heading = f"## {name.replace('_', ' ').capitalize()}"
    match value:
        case [{"heading": str(), "body": str()}, *_]:
            return [line for item in value for line in (f"## {_inline(item['heading'])}", "", item["body"], "")]
        case list():
            bullets = [
                "; ".join(f"{k}: {v}" for k, v in item.items()) if isinstance(item, dict) else str(item)
                for item in value
            ]
            return [heading, "", *(f"- {_inline(bullet)}" for bullet in bullets), ""]
        case dict():
            return [heading, "", *(f"- {key}: {_inline(str(item))}" for key, item in value.items()), ""]
        case _:
            return [heading, "", str(value), ""]


def compose_note(
    draft: DraftModel, *, topic: str, findings: Sequence[Finding], domain_name: str
) -> tuple[dict[str, Any], str]:
    """Frontmatter and body of the wiki note for an approved draft.

    ``evidence`` holds everything the run collected, not only what the draft cites, so the
    next run on this topic can reuse all of it.
    """
    domain_tag = re.sub(r"[\W_]+", "-", domain_name.lower()).strip("-")
    links = [f"[[{link}]]" for link in draft.wikilinks]
    meta = {
        "title": draft.title,
        "topic": topic,
        "tags": list(dict.fromkeys([*draft.tags, "llm-wiki", *filter(None, [domain_tag])])),
        "created": draft.created,
        "sources": list(dict.fromkeys(finding.source for finding in findings)),
        "wikilinks": links,
        "evidence": [finding.model_dump() for finding in findings],
    }
    lines = [f"# {draft.title}", ""]
    for name, value in draft.model_dump().items():
        if name not in _NOT_IN_BODY:
            lines += _field_lines(name, value)
    lines += _evidence_lines(findings)
    lines += ["## Related", "", *(f"- {link}" for link in [*links, "[[index]]"])]
    return meta, "\n".join(lines) + "\n"


def compose_failure(
    state: WorkflowState, failures: Sequence[Failure], *, resolved: bool
) -> tuple[str, dict[str, Any], str]:
    """Title, frontmatter and body of the log for everything that went wrong in a run."""
    now = datetime.now().astimezone()
    findings = [Finding.model_validate(item) for item in state.get("evidence", [])]
    meta = {
        "topic": state["topic"],
        "tags": ["llm-wiki", "mistake"],
        "created": now.isoformat(timespec="seconds"),
        "resolved": resolved,
        "retry_count": state.get("retry_count", 0),
        "failures": [dict(failure) for failure in failures],
        "evidence": [finding.model_dump() for finding in findings],
    }
    lines = [f"# {_inline(state['topic'])}", "", f"Task: {_inline(state['task'])}", ""]
    for number, failure in enumerate(failures, 1):
        lines += [f"## {number}. {failure['status']} ({failure['node']})", "", failure["reason"], ""]
        if failure["missing"]:
            lines += ["Missing:", "", *(f"- {_inline(item)}" for item in failure["missing"]), ""]
    lines += _evidence_lines(findings)
    return f"{now:%Y-%m-%d} {state['topic']}", meta, "\n".join(lines).rstrip() + "\n"
