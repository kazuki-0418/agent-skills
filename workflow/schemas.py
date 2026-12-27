"""Deterministic validation: evidence, drafts, the domain interface and one sample domain."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Annotated, Any, ClassVar

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import PydanticCustomError

from integrations.obsidian.common import filename_problem, is_url, is_vault_path, normalize

from ._critic import DEFAULT_SPECULATIVE_WORDS, contains_word, find_speculation, iter_prose

# --------------------------------------------------------------------------
# Evidence
# --------------------------------------------------------------------------


NonBlank = Annotated[str, Field(min_length=1)]


def _locatable(value: str) -> str:
    if not (is_url(value) or is_vault_path(value)):
        raise ValueError("source must be an http(s) URL or a relative vault path ending in .md")
    return value


class Evidence(BaseModel):
    """One verified fact and where it came from. Every field is required and non-empty."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    claim: NonBlank = Field(description="The statement this evidence proves")
    source: NonBlank = Field(description="http(s) URL, or a vault path such as notes/topic.md")
    excerpt_or_fact: NonBlank = Field(description="Verbatim excerpt or exact fact found at the source")
    verified_at: NonBlank = Field(description="ISO 8601 date on which the source was checked")

    @field_validator("source")
    @classmethod
    def _source_is_locatable(cls, value: str) -> str:
        return _locatable(value)

    @field_validator("verified_at")
    @classmethod
    def _verified_at_is_a_date(cls, value: str) -> str:
        try:
            datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("verified_at must be an ISO 8601 date") from None
        return value

    @property
    def quote_key(self) -> tuple[str, str]:
        return self.source, normalize(self.excerpt_or_fact)


class Finding(Evidence):
    """Evidence tagged with the research gap it answers. This is what the wiki stores."""

    gap: NonBlank = Field(description="The research gap this answers, copied exactly")

    @property
    def key(self) -> tuple[str, str, str]:
        return normalize(self.gap), *self.quote_key


class ResearchResult(BaseModel):
    """What a researcher returns. ``notes`` is background; only ``evidence`` can support a claim."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    notes: str
    evidence: list[Finding]


# --------------------------------------------------------------------------
# Domain-agnostic base
# --------------------------------------------------------------------------


class Claim(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    text: NonBlank = Field(description="A factual statement made in the draft")
    evidence_refs: list[Annotated[int, Field(ge=0)]] = Field(
        min_length=1, description="0-based positions in the draft's evidence list"
    )


@dataclass(frozen=True)
class DraftIssue:
    message: str
    needs_research: bool = False  # missing evidence or speculation: rewriting alone cannot fix it
    gaps: tuple[str, ...] = ()  # what research has to verify, when it can be named


def _unsupported(kind: str, message: str, texts: Sequence[str]) -> PydanticCustomError:
    return PydanticCustomError(kind, "{message}", {"message": message, "texts": list(texts)})


class ObsidianMetadata(BaseModel):
    """What a draft needs to become a note. Its sources are its evidence, see ``DraftModel``."""

    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    title: str = Field(
        min_length=1,
        max_length=120,
        description='Also the file name, so it must not contain / : * ? " < > |, a backslash or ".."',
    )
    tags: list[Annotated[str, Field(max_length=50, pattern=r"^[\w/-]*[^\W\d][\w/-]*$")]] = Field(
        min_length=1, max_length=10, description="Obsidian tags: no spaces, no leading #, not only digits"
    )
    created: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Today, as YYYY-MM-DD")
    wikilinks: list[NonBlank] = Field(
        max_length=20, description="Names of related vault notes, without [[ ]]. May be empty."
    )

    @field_validator("title")
    @classmethod
    def _title_is_a_safe_file_name(cls, value: str) -> str:
        if problem := filename_problem(value):
            raise ValueError(f"title {problem}")
        return value

    @field_validator("created")
    @classmethod
    def _created_is_not_in_the_future(cls, value: str) -> str:
        # One day of slack for a writer in a time zone ahead of this machine.
        if date.fromisoformat(value) > date.today() + timedelta(days=1):
            raise ValueError("created must not be in the future")
        return value

    @field_validator("wikilinks")
    @classmethod
    def _wikilinks_name_notes(cls, value: list[str]) -> list[str]:
        for index, link in enumerate(value):
            if any(map(filename_problem, link.split("/"))) or set(link) & set("#^[]"):
                raise ValueError(f"item {index}, {link!r}, is not a note name")
        return value


class DraftModel(ObsidianMetadata):
    """Base for every domain's draft: note metadata, linked evidence, no forbidden or hedging words."""

    forbidden_words: ClassVar[tuple[str, ...]] = ()
    speculative_words: ClassVar[tuple[str, ...]] = DEFAULT_SPECULATIVE_WORDS

    evidence: list[Evidence] = Field(min_length=1)
    claims: list[Claim] = Field(min_length=1, description="Every factual statement in the draft")

    @model_validator(mode="after")
    def _claims_point_at_evidence(self) -> DraftModel:
        dangling = [
            claim.text for claim in self.claims if any(ref >= len(self.evidence) for ref in claim.evidence_refs)
        ]
        if dangling:
            message = f"claims refer to evidence that does not exist: {'; '.join(dangling)}"
            raise _unsupported("evidence_link", message, dangling)
        return self

    @model_validator(mode="after")
    def _reject_speculation(self) -> DraftModel:
        found = find_speculation(self.model_dump(), self.speculative_words)
        if found:
            message = "speculative wording: " + "; ".join(f'"{word}" in "{text}"' for word, text in found)
            raise _unsupported("speculation", message, [text for _, text in found])
        return self

    @model_validator(mode="after")
    def _reject_forbidden_words(self) -> DraftModel:
        texts = list(iter_prose(self.model_dump()))
        found = [w for w in self.forbidden_words if any(contains_word(t, w) for t in texts)]
        if found:
            raise ValueError(f"forbidden words found: {', '.join(found)}")
        return self


def _unsupported_texts(error: Any, draft: Any) -> list[str]:
    """The claim behind a validation error, when the raw draft lets us name it."""
    if "texts" in (context := error.get("ctx") or {}):
        return context["texts"]
    match error["loc"], draft:
        case ("claims" | "evidence" as field, int(index), *_), dict():
            item = draft[field][index]
            text = item.get("text" if field == "claims" else "claim") if isinstance(item, dict) else None
            if isinstance(text, str) and text.strip():
                return [text.strip()]
    return []


def _lacks_evidence(error: Any) -> bool:
    """Whether only research can fix this validation error.

    Anything else, such as an extra field, a wrong type or a blank claim, is a matter of
    form that the generator can fix by writing the draft again.
    """
    kind = error["type"]
    if kind in ("evidence_link", "speculation"):
        return True
    match error["loc"]:
        case ("evidence",) | ("claims",) | ("claims", _, "evidence_refs"):
            return kind in ("missing", "too_short")
        case ("claims", _, "evidence_refs", _):
            return kind == "greater_than_equal"  # a negative position points at nothing
        case ("evidence", _, field):
            return kind in ("missing", "string_too_short") or (field == "source" and kind == "value_error")
    return False


def _to_gaps(texts: Sequence[str]) -> tuple[str, ...]:
    return tuple(f'Find evidence for, or correct: "{text}"' for text in texts)


@dataclass(frozen=True)
class DomainSpec:
    """Everything the workflow needs to know about a domain."""

    name: str
    draft_model: type[DraftModel]
    research_guidelines: str
    generation_guidelines: str
    critic_criteria: tuple[str, ...]  # added to the generic rubric in SKILL.md
    brief_model: type[BaseModel] | None = None  # when set, pre_production_brief is required before generate
    generator_context_kinds: tuple[str, ...] | None = None  # None: all vault_context notes reach the generator
    critic_context_kinds: tuple[str, ...] | None = None  # None: all vault_context notes reach the critic

    def check_draft(
        self,
        draft: Any,
        collected: Sequence[Evidence] | None = None,
        *,
        vault_context: Sequence[Mapping[str, str]] | None = None,
    ) -> list[DraftIssue]:
        """Return every problem found; empty means valid.

        With ``collected``, the draft may cite only that evidence. Otherwise a
        generator could satisfy the schema by inventing a source.

        ``vault_context`` is optional background from the vault (untrusted); domains may
        use it for deterministic checks such as surface repetition against recent notes.
        """
        try:
            model = self.draft_model.model_validate(draft)
        except ValidationError as exc:
            return [
                DraftIssue(
                    message=f"{'.'.join(map(str, error['loc'])) or 'draft'}: {error['msg']}",
                    needs_research=_lacks_evidence(error),
                    gaps=_to_gaps(_unsupported_texts(error, draft)),
                )
                for error in exc.errors(include_url=False)
            ]
        issues: list[DraftIssue] = []
        if vault_context:
            checker = getattr(self.draft_model, "check_vault_repetition", None)
            if checker:
                issues.extend(DraftIssue(message=message) for message in checker(model, vault_context))
        if collected is None:
            return issues
        known = {item.quote_key for item in collected}
        issues.extend(
            DraftIssue(
                message=f"evidence.{index}: {item.source} with this excerpt was not collected by research or the wiki",
                needs_research=True,
                gaps=_to_gaps([item.claim]),
            )
            for index, item in enumerate(model.evidence)
            if item.quote_key not in known
        )
        return issues

    def validate_draft(self, draft: Any) -> list[str]:
        """Return concrete errors as ``field.path: message``; empty means valid."""
        return [issue.message for issue in self.check_draft(draft)]


# --------------------------------------------------------------------------
# Sample domain: technical article brief
# --------------------------------------------------------------------------


class ArticleSection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    heading: str = Field(min_length=3, max_length=80)
    body: str = Field(min_length=80, max_length=2000)


class TechnicalArticleBrief(DraftModel):
    forbidden_words: ClassVar[tuple[str, ...]] = (
        "TODO",
        "TBD",
        "FIXME",
        "lorem ipsum",
        "as an AI language model",
        "ここに記入",
    )

    title: str = Field(min_length=10, max_length=80)
    audience: str = Field(min_length=5, max_length=200)
    summary: str = Field(min_length=50, max_length=400)
    sections: list[ArticleSection] = Field(min_length=2, max_length=8)
    key_takeaways: list[Annotated[str, Field(min_length=10, max_length=200)]] = Field(
        min_length=2, max_length=7
    )
    references: list[Annotated[str, AfterValidator(_locatable)]] = Field(
        min_length=1, description="Sources of evidence items: each an http(s) URL or a vault path"
    )

    @field_validator("sections")
    @classmethod
    def _headings_are_unique(cls, value: list[ArticleSection]) -> list[ArticleSection]:
        headings = [section.heading.casefold() for section in value]
        if len(set(headings)) != len(headings):
            raise ValueError("section headings must be unique")
        return value


TECHNICAL_ARTICLE = DomainSpec(
    name="technical article brief",
    draft_model=TechnicalArticleBrief,
    research_guidelines=(
        "Collect facts, figures, version constraints and trade-offs an engineer would need. "
        "Prefer primary sources. Say plainly in the notes what you could not confirm."
    ),
    generation_guidelines=(
        "Write for working engineers. Lead with the problem, then the approach, then its limits. "
        "Use only facts and sources found in the evidence. A source is a URL or a vault path: "
        "list it in references exactly as the evidence has it, and never make up a URL for a vault path."
    ),
    critic_criteria=(
        "The stated audience could act on the brief without looking up undefined terms.",
        "Every entry in `references`, whether a URL or a vault path, is the source of an evidence item "
        "and supports a claim in the brief.",
        "At least one section states a limitation, trade-off, or failure mode of the approach.",
        "Each key takeaway follows from a section body rather than introducing a new claim.",
    ),
)


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

# Imported down here because a domain module builds on the classes above.
from .domains.canpitch_reel import CANPITCH_REEL_SCRIPT, CanpitchReelScriptDraft, ReelBeat  # noqa: E402, F401
from .domains.canpitch_reel_brief import (  # noqa: E402, F401
    CanpitchReelPreProductionBrief,
    load_brief_file,
)

# The names that ``python -m workflow --domain`` accepts.
DOMAINS: dict[str, DomainSpec] = {
    "technical_article": TECHNICAL_ARTICLE,
    "canpitch_reel": CANPITCH_REEL_SCRIPT,
}


def get_domain(name: str) -> DomainSpec:
    try:
        return DOMAINS[name]
    except KeyError:
        raise ValueError(f"unknown domain {name!r}: choose from {', '.join(sorted(DOMAINS))}") from None
