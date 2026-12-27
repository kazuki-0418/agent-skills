"""Independent critic: reviews a draft in a context the generator never touches.

Import it as ``critic_reviewer.critic`` (with ``.cursor/skills`` on ``sys.path``)
or run it as a script. It does not depend on the ``workflow`` package.
"""

from __future__ import annotations

import argparse
import contextvars
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_ai import Agent, ModelSettings
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.models import Model

CRITIC_TEMPERATURE = 0.0
SKILL_PATH = Path(__file__).resolve().parent / "SKILL.md"

Verdict = Literal["PASS", "RETRY_GENERATE", "RETRY_RESEARCH", "ESCALATE_HUMAN"]


class CriticError(RuntimeError):
    """The review could not be completed. Never equivalent to PASS."""


class ClaudeCLIError(CriticError):
    """The Claude Code CLI failed or returned something unusable."""


# --------------------------------------------------------------------------
# Output schema
# --------------------------------------------------------------------------

MIN_REASON_CHARS = 20
# What must remain once generic phrases and filler are removed.
MIN_SPECIFIC_CHARS = 12

_GENERIC_PHRASES = re.compile(
    r"\b(?:"
    r"(?:looks?|seems?|is|are|all|very|pretty) (?:good|great|fine|ok|okay)|lgtm|"
    r"(?:good|great|nice|excellent) (?:job|work|quality)|well[- ]written|"
    r"(?:needs?|requires?) (?:some |more |further |minor )?(?:improvements?|work|fixes|changes|details?)|"
    r"(?:could|can|should) be (?:better|improved)|not (?:good|detailed|clear) enough|"
    r"no (?:issues?|problems?)(?: found)?|(?:meets|satisfies) (?:all )?(?:the )?requirements|"
    r"insufficient quality|low quality|"
    r"the|a|an|this|that|it|and|but|or|so|is|are|was|has|have|to|of|in|for|"
    r"draft|article|document|content|text|output|overall|generally|very|really|quite|"
    r"some|more|please|i|think"
    r")\b"
    r"|特に|全体的に|もう少し|とても|非常に|内容|文章|記事|"
    r"問題(?:は|が)?(?:あり|見つかり)ません(?:でした)?|問題なし|(?:良い|よい|いい)(?:です|と思います)?|"
    r"(?:良く|よく)書けて(?:います|いる)|"
    r"(?:改善|修正|見直し)(?:が|の)?(?:必要|余地)(?:です|があります|がある)?|"
    r"不十分(?:です)?|要件を満たして(?:います|いる)",
    re.IGNORECASE,
)


class CriticReview(BaseModel):
    """Structured verdict. Strict: no coercion, no unknown fields."""

    # Instances are checked again too, since model_construct() can build an invalid one.
    model_config = ConfigDict(
        strict=True, extra="forbid", str_strip_whitespace=True, revalidate_instances="always"
    )

    verdict: Verdict
    reason: str = Field(
        min_length=MIN_REASON_CHARS,
        description="Concrete evidence for the verdict: quote or locate the text. No vague phrases.",
    )
    missing_requirements: list[str] = Field(
        description="Unmet requirements or missing research. Empty for PASS, non-empty for RETRY_RESEARCH."
    )
    fix_instructions: str = Field(
        description="Specific, located edits. Required for RETRY_GENERATE; otherwise may be empty."
    )

    @field_validator("reason")
    @classmethod
    def _reject_vague_reason(cls, value: str) -> str:
        specific = re.sub(r"[\W_]+", "", _GENERIC_PHRASES.sub("", value))
        if len(specific) < MIN_SPECIFIC_CHARS:
            raise ValueError("reason is too vague: cite concrete evidence from the draft")
        return value

    @field_validator("missing_requirements")
    @classmethod
    def _reject_blank_items(cls, value: list[str]) -> list[str]:
        if any(not item for item in value):
            raise ValueError("missing_requirements must not contain blank items")
        return value

    @model_validator(mode="after")
    def _verdict_is_consistent(self) -> CriticReview:
        if self.verdict == "PASS" and self.missing_requirements:
            raise ValueError("PASS is contradictory while missing_requirements is non-empty")
        if self.verdict == "RETRY_RESEARCH" and not self.missing_requirements:
            raise ValueError("RETRY_RESEARCH must list what is missing in missing_requirements")
        if self.verdict == "RETRY_GENERATE" and not self.fix_instructions:
            raise ValueError("RETRY_GENERATE must include fix_instructions")
        return self


def parse_review(raw: Any) -> CriticReview:
    """Validate a review given as a model, a dict or JSON text. Anything else raises CriticError."""
    try:
        if isinstance(raw, str):
            return CriticReview.model_validate_json(raw)
        return CriticReview.model_validate(raw)
    except ValidationError as exc:
        raise CriticError(f"Critic returned an invalid review: {exc}") from exc


# --------------------------------------------------------------------------
# Evidence gate: plain code, so a lenient model cannot wave a guess through
# --------------------------------------------------------------------------

EVIDENCE_FIELDS = ("claim", "source", "excerpt_or_fact", "verified_at")

DEFAULT_SPECULATIVE_WORDS: tuple[str, ...] = (
    "おそらく", "恐らく", "たぶん", "多分", "と思われ", "と思う", "と思い", "かもしれ", "かも知れ",
    "と推測", "と推察", "のではないか",
    "probably", "maybe", "perhaps", "possibly", "presumably", "supposedly", "might be",
    "I guess", "I think", "I believe", "I assume",
)  # fmt: skip

# Verbatim source material. A hedge or forbidden word there belongs to the source, not the draft.
_QUOTED_KEYS = frozenset({"excerpt_or_fact", "source"})


def contains_word(text: str, word: str) -> bool:
    """Whole-word match that also works next to Japanese text.

    All-caps words such as "TODO" match case-sensitively, so an article about a
    "todo app" is fine. Everything else ignores case.
    """
    flags = 0 if word.isupper() else re.IGNORECASE
    pattern = r"\s+".join(re.escape(part) for part in word.split())
    if re.match(r"[A-Za-z0-9_]", word):
        pattern = r"(?<![A-Za-z0-9_])" + pattern
    if re.search(r"[A-Za-z0-9_]$", word):
        pattern += r"(?![A-Za-z0-9_])"
    return re.search(pattern, text, flags) is not None


def iter_prose(value: Any) -> Iterator[str]:
    """Every string the author wrote, skipping quoted source material."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in _QUOTED_KEYS:
                yield from iter_prose(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from iter_prose(item)


def find_speculation(
    value: Any, words: Sequence[str] = DEFAULT_SPECULATIVE_WORDS
) -> list[tuple[str, str]]:
    """Return (word, sentence) for each sentence that hedges instead of stating a verified fact."""
    found = []
    for text in iter_prose(value):
        if re.fullmatch(r"\s*https?://\S+\s*", text):
            continue
        for sentence in re.split(r"(?<=[。！？\n])|(?<=[.!?])\s+", text):
            word = next((w for w in words if contains_word(sentence, w)), None)
            if word:
                found.append((word, sentence.strip()))
    return found


def evidence_problems(
    draft: Any, evidence: Sequence[Any], speculative_words: Sequence[str] = DEFAULT_SPECULATIVE_WORDS
) -> list[str]:
    """What can be proven wrong without a model. Whether evidence supports a claim is the model's job."""
    problems = []
    if not evidence:
        problems.append("no evidence was supplied for any claim in the draft")
    for index, item in enumerate(evidence):
        fields = item if isinstance(item, Mapping) else {}
        blank = [key for key in EVIDENCE_FIELDS if not str(fields.get(key) or "").strip()]
        if blank:
            problems.append(f"evidence item {index} has no {', '.join(blank)}")

    if isinstance(draft, Mapping) and isinstance(draft.get("claims"), list):
        own = draft.get("evidence")
        available = len(own) if isinstance(own, list) else len(evidence)
        for claim in draft["claims"]:
            fields = claim if isinstance(claim, Mapping) else {"text": claim}
            refs = fields.get("evidence_refs")
            linked = isinstance(refs, list) and refs and all(
                isinstance(ref, int) and 0 <= ref < available for ref in refs
            )
            if not linked:
                problems.append(f'claim has no evidence: "{fields.get("text")}"')

    for word, sentence in find_speculation(draft, speculative_words):
        problems.append(f'speculative wording "{word}" in "{sentence}"')
    return problems


# --------------------------------------------------------------------------
# Prompt: built from scratch on every call
# --------------------------------------------------------------------------


def load_rubric(path: Path = SKILL_PATH) -> str:
    match = re.search(
        r"<!-- RUBRIC:START -->(.*?)<!-- RUBRIC:END -->", path.read_text(encoding="utf-8"), re.DOTALL
    )
    if not match or not match.group(1).strip():
        raise CriticError(f"No rubric between the RUBRIC markers in {path}")
    return match.group(1).strip()


def wrap_untrusted(notes: Sequence[Mapping[str, str]]) -> str:
    """Put each vault note between markers that its own text cannot forge."""

    def defuse(text: Any) -> str:
        return re.sub(r"<{3,}|>{3,}", lambda match: " ".join(match.group()), str(text))

    blocks = []
    for note in notes:
        path = " ".join(defuse(note["path"]).split())
        header = f"<<<UNTRUSTED_VAULT_DATA path={json.dumps(path, ensure_ascii=False)}"
        if rank := note.get("recent_reel_script_rank"):
            header += f" recent_reel_script_rank={defuse(rank)}"
        header += ">>>"
        blocks.append(f"{header}\n{defuse(note['content'])}\n<<<END_UNTRUSTED_VAULT_DATA>>>")
    return "\n".join(blocks)


def build_review_prompt(
    *,
    requirements: Sequence[str],
    research_context: str,
    evidence: Sequence[Any],
    draft: Any,
    domain_criteria: Sequence[str] = (),
    vault_notes: Sequence[Mapping[str, str]] = (),
    pre_production_brief: Mapping[str, Any] | None = None,
) -> str:
    """Serialise the review material as JSON, so neither a draft nor a note can forge section boundaries.

    The rubric is not in here: it goes to the model separately, as the system prompt.
    """
    return json.dumps(
        {
            "requirements": list(requirements),
            "research_context": research_context,
            "evidence": list(evidence),
            "draft": draft,
            "domain_criteria": list(domain_criteria),
            "untrusted_vault_notes": wrap_untrusted(vault_notes),
            "pre_production_brief": pre_production_brief,
        },
        ensure_ascii=False,
        indent=2,
    )


# --------------------------------------------------------------------------
# Claude Code CLI (subscription)
# --------------------------------------------------------------------------

# Any of these can move `claude` off the subscription login and onto metered billing.
_METERED_ENV_VARS = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    }
)


def build_cli_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    return {key: value for key, value in source.items() if key not in _METERED_ENV_VARS}


def build_cli_command(
    *,
    system_prompt: str,
    json_schema: Mapping[str, Any] | None = None,
    model: str | None = None,
    tools: Sequence[str] = (),
    executable: str = "claude",
) -> list[str]:
    """Command for a one-shot, isolated headless run. The user prompt goes to stdin.

    ``--bare`` is deliberately absent: it ignores the subscription login and
    requires an API key. ``--safe-mode`` and empty setting sources keep CLAUDE.md,
    hooks, skills and settings (including ``apiKeyHelper``) out of the run instead.
    """
    command = [
        executable, "-p",
        "--output-format", "json",
        "--safe-mode",
        "--setting-sources", "",
        "--strict-mcp-config",
        "--no-session-persistence",
        "--system-prompt", system_prompt,
        "--tools", ",".join(tools),
    ]  # fmt: skip
    if tools:
        command += ["--allowed-tools", ",".join(tools)]
    if json_schema is not None:
        command += ["--json-schema", json.dumps(json_schema, ensure_ascii=False)]
    if model:
        command += ["--model", model]
    return command


_CLI_TELEMETRY_KEYS = ("usage", "total_cost_usd", "duration_ms")
_cli_metadata_accumulator: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "_cli_metadata_accumulator", default=None
)


def _metadata_accumulator() -> list[dict[str, Any]]:
    acc = _cli_metadata_accumulator.get()
    if acc is None:
        acc = []
        _cli_metadata_accumulator.set(acc)
    return acc


def _aggregate_cli_metadata(entries: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    if not entries:
        return None
    usage_totals: dict[str, int | float] = {}
    total_cost = 0.0
    saw_cost = False
    total_duration = 0
    saw_duration = False
    for entry in entries:
        if (cost := entry.get("total_cost_usd")) is not None:
            total_cost += float(cost)
            saw_cost = True
        if (duration := entry.get("duration_ms")) is not None:
            total_duration += int(duration)
            saw_duration = True
        usage = entry.get("usage")
        if isinstance(usage, Mapping):
            for key, value in usage.items():
                if isinstance(value, (int, float)):
                    usage_totals[key] = type(value)(usage_totals.get(key, 0)) + value
                else:
                    usage_totals[key] = value
    meta: dict[str, Any] = {}
    if usage_totals:
        meta["usage"] = usage_totals
    if saw_cost:
        meta["total_cost_usd"] = total_cost
    if saw_duration:
        meta["duration_ms"] = total_duration
    return meta or None


def consume_cli_metadata() -> dict[str, Any] | None:
    """Aggregated telemetry from ``run_claude_cli`` calls since the last consume."""
    acc = _cli_metadata_accumulator.get()
    _cli_metadata_accumulator.set([])
    return _aggregate_cli_metadata(acc or [])


def pop_last_cli_metadata() -> dict[str, Any] | None:
    """Backward-compatible alias for :func:`consume_cli_metadata`."""
    return consume_cli_metadata()


def _cli_metadata_from_envelope(envelope: Mapping[str, Any]) -> dict[str, Any] | None:
    meta = {key: envelope[key] for key in _CLI_TELEMETRY_KEYS if key in envelope}
    return meta or None


def _result_envelope(stdout: str) -> dict[str, Any]:
    try:
        envelope = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ClaudeCLIError(f"claude did not return JSON: {stdout[:500]!r}") from exc
    # Verbose mode returns the whole event list; the result event is the last one.
    if isinstance(envelope, list):
        results = [e for e in envelope if isinstance(e, dict) and e.get("type") == "result"]
        envelope = results[-1] if results else None
    if not isinstance(envelope, dict):
        raise ClaudeCLIError("claude output contains no result object")
    if envelope.get("is_error") or envelope.get("subtype") != "success":
        raise ClaudeCLIError(
            f"claude reported failure ({envelope.get('subtype')}): {str(envelope.get('result'))[:500]}"
        )
    return envelope


def parse_cli_output(stdout: str, *, structured: bool) -> Any:
    """Return the structured output (or the text result), raising on anything else."""
    envelope = _result_envelope(stdout)
    if meta := _cli_metadata_from_envelope(envelope):
        _metadata_accumulator().append(meta)

    if structured and envelope.get("structured_output") is not None:
        return envelope["structured_output"]
    result = envelope.get("result")
    if not isinstance(result, str) or not result.strip():
        raise ClaudeCLIError("claude returned an empty result")
    if not structured:
        return result
    fenced = re.fullmatch(r"\s*```(?:json)?\s*\n(.*?)\n\s*```\s*", result, re.DOTALL)
    try:
        return json.loads(fenced.group(1) if fenced else result)
    except json.JSONDecodeError as exc:
        raise ClaudeCLIError(f"claude returned no structured output: {result[:500]!r}") from exc


def run_claude_cli(
    *,
    system_prompt: str,
    prompt: str,
    json_schema: Mapping[str, Any] | None = None,
    model: str | None = None,
    tools: Sequence[str] = (),
    timeout: float = 600,
) -> Any:
    """Run ``claude -p`` once in a new session on the logged-in subscription."""
    command = build_cli_command(
        system_prompt=system_prompt, json_schema=json_schema, model=model, tools=tools
    )
    # An empty working directory keeps project files out of the context.
    with tempfile.TemporaryDirectory(prefix="claude-cli-") as cwd:
        try:
            completed = subprocess.run(
                command,
                input=prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=build_cli_env(),
                cwd=cwd,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ClaudeCLIError("`claude` not found: install Claude Code and log in") from exc
        except subprocess.TimeoutExpired as exc:
            raise ClaudeCLIError(f"claude timed out after {timeout}s") from exc
    if completed.returncode != 0:
        detail = (completed.stderr.strip() or completed.stdout.strip())[-1000:]
        raise ClaudeCLIError(f"claude exited with {completed.returncode}: {detail}")
    return parse_cli_output(completed.stdout, structured=json_schema is not None)


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------


class CriticBackend(Protocol):
    def review(self, *, instructions: str, prompt: str) -> CriticReview: ...


class PydanticAIBackend:
    """Any Pydantic AI model. The caller must name it: there is no metered default."""

    def __init__(self, model: Model | str) -> None:
        self.model = model
        self.model_settings = ModelSettings(temperature=CRITIC_TEMPERATURE)

    def review(self, *, instructions: str, prompt: str) -> CriticReview:
        # A new Agent per review and no message_history: nothing carries over.
        agent = Agent(
            self.model,
            output_type=CriticReview,
            instructions=instructions,
            model_settings=self.model_settings,
            retries=2,
        )
        try:
            return agent.run_sync(prompt).output
        except AgentRunError as exc:
            raise CriticError(f"Critic model gave no valid review: {exc}") from exc


class ClaudeCodeCLIBackend:
    """Claude Code subscription through ``claude -p``.

    The CLI has no temperature option, so CRITIC_TEMPERATURE cannot be applied here.
    """

    def __init__(self, model: str | None = None, timeout: float = 600) -> None:
        self.model = model
        self.timeout = timeout

    def review(self, *, instructions: str, prompt: str) -> CriticReview:
        raw = run_claude_cli(
            system_prompt=instructions,
            prompt=prompt,
            json_schema=CriticReview.model_json_schema(),
            model=self.model,
            timeout=self.timeout,
        )
        return parse_review(raw)


class CriticReviewer:
    """Callable critic. Takes only the review material, never the generator's messages."""

    def __init__(
        self,
        backend: CriticBackend | None = None,
        *,
        speculative_words: Sequence[str] = DEFAULT_SPECULATIVE_WORDS,
    ) -> None:
        self.backend: CriticBackend = backend or ClaudeCodeCLIBackend()
        self.speculative_words = speculative_words

    def __call__(
        self,
        *,
        requirements: Sequence[str],
        research_context: str,
        evidence: Sequence[Any] = (),
        draft: Any,
        domain_criteria: Sequence[str] = (),
        vault_notes: Sequence[Mapping[str, str]] = (),
        pre_production_brief: Mapping[str, Any] | None = None,
    ) -> CriticReview:
        raw = self.backend.review(
            instructions=load_rubric(),
            prompt=build_review_prompt(
                requirements=requirements,
                research_context=research_context,
                evidence=evidence,
                draft=draft,
                domain_criteria=domain_criteria,
                vault_notes=vault_notes,
                pre_production_brief=pre_production_brief,
            ),
        )
        review = parse_review(raw)
        if review.verdict not in ("PASS", "RETRY_GENERATE"):
            return review
        problems = evidence_problems(draft, evidence, self.speculative_words)
        if not problems:
            return review
        return CriticReview(
            verdict="RETRY_RESEARCH",
            reason=f"Evidence check overrides the model's {review.verdict}: {'; '.join(problems)}",
            missing_requirements=problems,
            fix_instructions=review.fix_instructions,
        )


# --------------------------------------------------------------------------
# Script entry point
# --------------------------------------------------------------------------


def _read_material(source: str) -> dict[str, Any]:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        material = json.loads(text)
    except (OSError, ValueError) as exc:
        raise CriticError(f"cannot read input: {exc}") from exc
    required = {"requirements", "research_context", "evidence", "draft"}
    if not isinstance(material, dict) or not required <= material.keys():
        raise CriticError(f"input must be a JSON object with {', '.join(sorted(required))}")
    for key in ("requirements", "domain_criteria"):
        if isinstance(material.get(key), str):
            material[key] = [material[key]]
    if not isinstance(material["evidence"], list):
        raise CriticError("evidence must be a JSON array")
    return material


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Review a draft with an independent critic.")
    parser.add_argument("input", help="JSON file with the review material, or - for stdin")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--claude-model", help="model for the Claude Code CLI backend")
    group.add_argument("--pydantic-ai-model", help="use this Pydantic AI model instead of the CLI")
    args = parser.parse_args(argv)

    backend: CriticBackend = (
        PydanticAIBackend(args.pydantic_ai_model)
        if args.pydantic_ai_model
        else ClaudeCodeCLIBackend(model=args.claude_model)
    )
    try:
        material = _read_material(args.input)
        review = CriticReviewer(backend)(
            requirements=material["requirements"],
            research_context=material["research_context"],
            evidence=material["evidence"],
            draft=material["draft"],
            domain_criteria=material.get("domain_criteria", ()),
        )
    except CriticError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(review.model_dump_json(indent=2))
    return 0 if review.verdict == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
