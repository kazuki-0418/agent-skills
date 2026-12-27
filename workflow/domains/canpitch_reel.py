"""Domain: script for a short canpitch reel.

Wording rules, hedges in the draft's own wording included, raise plain ``ValueError``, which
``_lacks_evidence`` leaves to the generator (RETRY_GENERATE). Only missing evidence and hedged
facts go back to research (RETRY_RESEARCH).

``workflow.schemas`` re-exports everything public here; import it from there or from ``workflow``.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .._critic import DEFAULT_SPECULATIVE_WORDS, find_speculation, iter_prose
from ..schemas import DomainSpec, DraftModel, NonBlank, _unsupported
from .canpitch_reel_brief import CanpitchReelPreProductionBrief

APP_DESCRIPTION = "ビジネス英語のスピーキング練習アプリ"


def _fold(text: str) -> str:
    """Ignore case and full-width or half-width forms."""
    return unicodedata.normalize("NFKC", text).casefold()


# 「〜しておく」「〜しておこう」「〜しとこ」 at the end of a clause: the speaker's note to self.
# 「〜しておいて」 and 「覚えておくと便利」 speak to the viewer and are fine.
_SELF_TALK_ENDING = re.compile(
    r"(?:[てで][お置](?:くべし|く|こう?|きましょう|きます|きたい)"
    r"|(?<!ちょ)(?:しと|えと|やっと)(?:く|こう?|きましょう|きます|きたい)"
    r"|(?<!ちょ)(?<!ぐ)(?:いと)(?:く|こう?|きましょう|きます|きたい)"  # 〜いておきます; not ぐいと+来る
    r"|(?<!ちょ)(?:"
    r"(?<=[ぁ-ん])(?<!す)(?<!ぱ)(?<!さ)(?<!サ)(?<!ぐ)(?<!き)(?<!ず)(?<!は)っと(?:きましょう|きます|きたい)"
    r"|(?<=[ぁ-ん][ぁ-ん])(?<!でぐ)(?<!がぐ)(?<!はぐ)(?<!をぐ)(?<!にぐ)(?<!のぐ)"
    r"(?<!です)(?<!ます)(?<!では)(?<!には)っと(?:きましょう|きます|きたい)"
    r"|(?<=[一-龠ァ-ヶ])っと(?:きましょう|きます|きたい)"  # 〜っておきます
    r")"
    r"|(?<!ちょ)[しっえんい]と(?:く|こう?)|んど(?:く|こう?|きましょう|きます|きたい))"  # not ちょっとこう
    r"(?!(?<=く)な[よね]?(?!\w))"  # 「しておくな(よ・ね)」 tells the viewer not to
    r"(?:かな|っと|[ねよなわかぞぜ])*ー*(?!\w)"
)
_APP_NAME = re.compile(r"canpitch|キャン[\s・･-]*ピッチ")

# The live meeting practice feature is not released, so no sentence may offer it. A sentence is
# an offer when it names meeting practice AND says it is available or mentions the app.
#   offer:     会議の練習ができる / アプリでミーティング練習 / You can practice real meetings now
#   not offer: 会議の練習機能は準備中 / 会議の練習相手がいない / 会議の前に練習できる
# In the app note the app is the subject already, so naming meeting practice is enough.
# Anything subtler is left to the critic.
_MEETING_JA = r"(?:会議|ミーティング|mtg|打ち?合わ?せ)"
_MEETING_PRACTICE_JA = re.compile(
    rf"{_MEETING_JA}[のをも]?(?:練習|リハーサル|ロープレ|ロールプレイ|シミュレーション)|模擬{_MEETING_JA}"
)
_OFFER_JA = re.compile(r"(?:でき|出来|使え)(?!な|ませ|ず)|(?<!不)可能|対応|機能|モード|搭載|アプリ|canpitch|キャンピッチ")
_NO_OFFER_JA = re.compile(  # looked for after the practice phrase
    r"(?:でき|出来|使え)(?:な|ませ|ず)|未対応|不可能|対応してい(?:な|ませ)"
    r"|(?:わけ|アプリ|機能|モード)(?:では|じゃ)(?:な|ありません)"
    r"|(?:^|アプリ|機能|モード|相手|機会|場所|時間)[がはも]?(?:な[いくか]|ありません|いな|いません|欲し|ほし)"
)
_PENDING = re.compile(
    r"準備中(?!だった)|開発中(?!だった)|近日|今後(?:追加|対応|公開)|(?:追加|対応|公開|提供|リリース|開始)予定"
    r"|coming soon|not yet|in development|planned"
)
_MEETING_PRACTICE_EN = re.compile(
    r"\bmeetings? (?:practi[cs]es?|rehearsals?|simulat(?:ions?|ors?)|role-?plays?)\b"
    r"|\b(?:practi[cs]e|practi[cs]ing|rehears(?:e|ing)|simulat(?:e|ing)) "
    r"(?:(?:a|an|the|your|next|upcoming|real|live|actual|online|business|english) )*meetings?\b"
)
_OFFER_EN = re.compile(r"\b(?:can|now|available|lets?|apps?|features?|modes?|canpitch)\b")
# A negation counts only next to the practice phrase: "without a partner" denies nothing.
_NO_OFFER_BEFORE_EN = re.compile(
    r"(?:(?:\b(?:cannot|never|not|no|without)|n['’]t)(?: [\w'’]+){0,2}"
    # 「does not currently offer live …」: only these words may stretch the gap
    r"|(?:\bcannot|\bnot|n['’]t)(?: (?:currently|yet))?"
    r" (?:offer|support|include|provide)(?: (?:a|an|any|live|real))*) $"
)
_NO_OFFER_AFTER_EN = re.compile(
    r"^(?: [\w'’]+){0,2}? (?:(?:is|are)(?: not|n['’]t)\b|(?:is |are )?unavailable\b)"
    # 「cannot be offered」, ending the clause: 「won\x27t be available for long」 still offers it
    r"|^(?: (?:features?|modes?))? (?:will (?:not|never)|won['’]t|cannot|can not|can['’]t)(?: (?:currently|yet))?"
    r" be (?:available|offered|supported|provided|included)"
    r"(?=(?: (?:yet|in (?:the |this |our )?app)\b)* ?(?:$|[,;:)]))"
)


def _offers_meeting_practice(text: str, *, about_app: bool = False) -> bool:
    # An aside with its own topic, such as (発表の機能は準備中), is judged apart. Others stay inline.
    folded = re.sub(
        r"\(([^()]*)\)",
        lambda m: f"。{m[1]}。" if _PENDING.search(m[1]) and re.search(r"[はも]", m[1]) else f" {m[1]} ",
        _fold(text),
    )
    for sentence in re.split(r"[。!?.\n]", folded):
        if _PENDING.search(sentence):
            continue
        matches = list(_MEETING_PRACTICE_JA.finditer(sentence))
        if matches and (about_app or _OFFER_JA.search(sentence)):
            ends = [match.start() for match in matches[1:]] + [len(sentence)]
            for match, end in zip(matches, ends):
                after = sentence[match.end() : end]
                if re.fullmatch(r"[と、や・]*", after) and end < len(sentence):
                    continue  # 「AとBはできません」: judged at B
                if not _NO_OFFER_JA.search(after):
                    return True
        for match in _MEETING_PRACTICE_EN.finditer(sentence):
            if not (about_app or _OFFER_EN.search(sentence)):
                continue
            if not (
                _NO_OFFER_BEFORE_EN.search(sentence[: match.start()])
                or _NO_OFFER_AFTER_EN.search(sentence[match.end() :])
            ):
                return True
    return False


# For the draft's own Japanese prose. English "I think" or "maybe" is the phrase being taught.
_JA_HEDGES = tuple(word for word in DEFAULT_SPECULATIVE_WORDS if not word.isascii())


def _letters(text: str) -> str:
    """Folded text without spaces or punctuation."""
    return re.sub(r"[\W_]+", "", _fold(text))


def _without_quote(text: str, quote: str) -> str:
    """Folded ``text`` minus each quote of ``quote``, however it is spaced or punctuated."""
    pattern = r"[\W_]*".join(map(re.escape, _letters(quote)))
    return re.sub(pattern, "。", _fold(text)) if pattern else text


# --- Mechanical checks (0-token, RETRY_GENERATE) ---------------------------------

# Spoken hook density: brisk VO at 0-3s. Non-ASCII (typical Japanese) vs pure ASCII English.
_HOOK_MAX_JA_CHARS = 45
_HOOK_MAX_ASCII_CHARS = 90
_REEL_MAX_SEC = 60.0
_MAX_BEAT_GAP_SEC = 0.5
# Float subtraction on parsed decimals can nudge an exact half-second gap above 0.5.
_TIMING_EPS_SEC = 1e-6
_JACCARD_REPEAT_THRESHOLD = 0.65
_SEQUENCE_REPEAT_THRESHOLD = 0.80
_MIN_SURFACE_COMPARE_CHARS = 8
_JA_SCRIPT = re.compile(
    r"[\u3040-\u309F\u30A0-\u30FF\uFF66-\uFF9F\u4E00-\u9FFF\u3400-\u4DBF]"
)

_TIMING_SEC = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*[-–—]\s*(\d+(?:\.\d+)?)\s*$",
)
_WIKI_SECTION = re.compile(r"^## (?P<title>.+?)\s*$(?P<body>.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def _collapse_ws(text: str) -> str:
    return " ".join(_fold(text).split())


def _contains_japanese_script(text: str) -> bool:
    return bool(_JA_SCRIPT.search(text))


def _hook_char_limit(text: str) -> int:
    return _HOOK_MAX_JA_CHARS if _contains_japanese_script(text) else _HOOK_MAX_ASCII_CHARS


def _parse_timing_range(value: str) -> tuple[float, float]:
    if not (match := _TIMING_SEC.match(value)):
        raise ValueError(f'invalid timing_sec "{value}" (expected start-end seconds, e.g. "0-3")')
    start, end = float(match.group(1)), float(match.group(2))
    if start < 0 or end < 0 or start >= end:
        raise ValueError(f"timing_sec must have non-negative start < end, got {value!r}")
    return start, end


def _validate_beat_timings(timing_values: Sequence[str]) -> None:
    if not timing_values:
        return
    ranges = []
    for index, value in enumerate(timing_values):
        try:
            ranges.append(_parse_timing_range(value))
        except ValueError as exc:
            raise ValueError(f"beats.{index}.timing_sec: {exc}") from exc
    if ranges[0][0] != 0:
        raise ValueError("beats: first beat must start at second 0")
    for index in range(1, len(ranges)):
        prev_end, curr_start = ranges[index - 1][1], ranges[index][0]
        if curr_start < prev_end:
            raise ValueError(
                f"beats.{index}.timing_sec: overlaps previous beat "
                f"(previous ends at {prev_end}, this starts at {curr_start})"
            )
        gap = curr_start - prev_end
        if gap > _MAX_BEAT_GAP_SEC + _TIMING_EPS_SEC:
            raise ValueError(
                f"beats.{index}.timing_sec: {gap:.2f}s silent gap after previous beat "
                f"(max {_MAX_BEAT_GAP_SEC}s)"
            )
    total = ranges[-1][1]
    if total > _REEL_MAX_SEC:
        raise ValueError(f"beats: total duration {total}s exceeds {_REEL_MAX_SEC}s")


def _bigrams(text: str) -> set[str]:
    compact = text.replace(" ", "")
    if len(compact) < 2:
        return set()
    return {compact[index : index + 2] for index in range(len(compact) - 1)}


def _jaccard_bigram_similarity(left: str, right: str) -> float:
    """Bigram Jaccard on NFKC-folded, whitespace-normalized surfaces."""
    a, b = _collapse_ws(left), _collapse_ws(right)
    if a == b:
        return 1.0
    if max(len(a), len(b)) < _MIN_SURFACE_COMPARE_CHARS:
        return 0.0
    bl, br = _bigrams(a), _bigrams(b)
    if not bl and not br:
        return 1.0 if a == b else 0.0
    union = bl | br
    return len(bl & br) / len(union) if union else 0.0


def _surfaces_too_similar(left: str, right: str) -> bool:
    a, b = _collapse_ws(left), _collapse_ws(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if max(len(a), len(b)) < _MIN_SURFACE_COMPARE_CHARS:
        return False
    if _jaccard_bigram_similarity(a, b) >= _JACCARD_REPEAT_THRESHOLD:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= _SEQUENCE_REPEAT_THRESHOLD


def _retry_generate_violations(draft: CanpitchReelScriptDraft) -> list[str]:
    """All deterministic RETRY_GENERATE checks in one pass (Pydantic stops after the first raise)."""
    errors: list[str] = []

    closing = _fold(draft.closing_line)
    if match := _SELF_TALK_ENDING.search(closing):
        errors.append(
            f'closing_line: self-talk ending "{match.group()}": tell the viewer what to do and when'
        )
    if _APP_NAME.search(closing):
        errors.append("closing_line: app name must not be spoken: move it to caption_and_app_note")

    for index, beat in enumerate(draft.beats):
        if _APP_NAME.search(_fold(beat.spoken_line)):
            errors.append(
                f"beats.{index}.spoken_line: app name must not be spoken: "
                "move it to on_screen_text or caption_and_app_note"
            )

    squeeze = lambda text: re.sub(r"[\W_]+", "", _fold(text))
    texts = [squeeze(text) for text in iter_prose(draft.model_dump())]
    forbidden = [word for word in draft.forbidden_words if any(squeeze(word) in text for text in texts)]
    if forbidden:
        errors.append(f"forbidden words found: {', '.join(forbidden)}")

    hook = _letters(draft.hook_line)
    if not hook or not any(hook in _letters(item.excerpt_or_fact) for item in draft.evidence):
        errors.append("hook_line must be cut from an evidence excerpt without rewording")

    meeting_offers = [text for text in iter_prose(draft.model_dump()) if _offers_meeting_practice(text)]
    if _offers_meeting_practice(draft.caption_and_app_note, about_app=True):
        meeting_offers.append(draft.caption_and_app_note)
    if meeting_offers:
        quoted = "; ".join(f'"{text}"' for text in dict.fromkeys(meeting_offers))
        errors.append(f"meeting practice is not available yet, but the draft offers it: {quoted}")

    limit = _hook_char_limit(draft.hook_line)
    hook_len = len(_collapse_ws(draft.hook_line))
    if hook_len > limit:
        kind = "Japanese/mixed" if _contains_japanese_script(draft.hook_line) else "English"
        errors.append(
            f"hook_line: {hook_len} characters after normalization exceeds {limit} "
            f"for a {kind} hook speakable within ~3s"
        )

    try:
        _validate_beat_timings([beat.timing_sec for beat in draft.beats])
    except ValueError as exc:
        errors.append(str(exc))

    return errors


def _wiki_section(content: str, heading: str) -> str | None:
    for match in _WIKI_SECTION.finditer(content):
        if match.group("title").casefold() == heading.casefold():
            body = match.group("body").strip()
            return body or None
    return None


def _surfaces_from_wiki_note(content: str) -> tuple[str | None, str | None]:
    """Hook line and payoff as saved in workflow wiki notes."""
    hook = _wiki_section(content, "Hook line")
    payoff = _wiki_section(content, "Business english payoff")
    if hook:
        hook = _collapse_ws(hook)
    if payoff:
        payoff = _collapse_ws(payoff)
    return hook, payoff


def _recent_reel_wiki_notes(vault_context: Sequence[Mapping[str, str]]) -> list[Mapping[str, str]]:
    ranked = [
        note
        for note in vault_context
        if note.get("kind") == "wiki" and note.get("recent_reel_script_rank")
    ]
    ranked.sort(key=lambda note: int(note["recent_reel_script_rank"]))
    if ranked:
        return ranked
    return [note for note in vault_context if note.get("kind") == "wiki" and _wiki_section(note.get("content", ""), "Hook line")]


class ReelBeat(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    timing_sec: NonBlank = Field(description='Start and end in seconds, such as "0-3"')
    spoken_line: NonBlank = Field(description="Exactly what the voice says")
    on_screen_text: NonBlank = Field(description="Exactly what the viewer reads")
    visual_emotion_reason: NonBlank = Field(
        description="What the picture shows, which emotion it carries, and why the viewer feels it here"
    )


class CanpitchReelScriptDraft(DraftModel):
    forbidden_words: ClassVar[tuple[str, ...]] = ("AI面接練習アプリ", "日本語なら言えるんだけどな")
    # A verbatim hook may say 「たぶん」, and "I think" is ordinary meeting English. Hedges are
    # rejected only where the draft states facts, see _reject_speculation.
    speculative_words: ClassVar[tuple[str, ...]] = ()

    format_type: NonBlank = Field(
        description=(
            "How the reel is told, such as inner_voice_picture_drama (主人公の頭の中の声が文字で見える、"
            "短い絵の劇), solo_pov or two_person_dialogue"
        )
    )
    target_pain: NonBlank = Field(
        description="The viewer's real pain, stated as a fact that the evidence proves. Never invented, no hedges."
    )
    hook_line: NonBlank = Field(
        description=(
            "The customer's own words, cut from an evidence excerpt without rewording. "
            "Its source belongs in evidence, never on screen."
        )
    )
    beats: list[ReelBeat] = Field(min_length=1, description="The whole reel in order, from second 0")
    business_english_payoff: NonBlank = Field(
        description="One sharp business-English phrase or reframe worth saving"
    )
    closing_line: NonBlank = Field(
        description=(
            "3-4 seconds, spoken to the viewer: one concrete next action and when to use it. "
            "No self-talk ending such as しておく, no app name."
        )
    )
    caption_and_app_note: NonBlank = Field(
        description=f"Caption or on-screen note that calls the app 「{APP_DESCRIPTION}」"
    )

    # The first failing model validator hides the rest, so the research one comes first: this
    # overrides the base validator to take its place. closing_line is checked at model level,
    # because a failing field validator would skip every model validator.
    @model_validator(mode="after")
    def _reject_speculation(self) -> CanpitchReelScriptDraft:
        facts = [self.target_pain, *(c.text for c in self.claims), *(e.claim for e in self.evidence)]
        found = find_speculation(facts, DEFAULT_SPECULATIVE_WORDS)
        # Dialogue (hook_line, beats) is a character speaking. These fields are our own words.
        own = [self.title, self.business_english_payoff, self.closing_line, self.caption_and_app_note]
        own = [_without_quote(text, self.hook_line) for text in own]  # quoting the hook is fine
        reworded = find_speculation(own, _JA_HEDGES)
        if not (found or reworded):
            return self
        message = "speculative wording: " + "; ".join(
            f'"{word}" in "{text}"' for word, text in found + reworded
        )
        if found:  # a hedged fact needs research, whatever else is wrong
            raise _unsupported("speculation", message, [text for _, text in found])
        raise ValueError(message)

    @model_validator(mode="after")
    def _reject_forbidden_words(self) -> CanpitchReelScriptDraft:
        """Overrides ``DraftModel._reject_forbidden_words``; runs every RETRY_GENERATE rule in one pass."""
        if violations := _retry_generate_violations(self):
            raise ValueError("; ".join(violations))
        return self

    @classmethod
    def check_vault_repetition(
        cls, draft: CanpitchReelScriptDraft, vault_context: Sequence[Mapping[str, str]]
    ) -> list[str]:
        """Surface overlap with recent saved reel scripts in vault_context (RETRY_GENERATE)."""
        errors: list[str] = []
        for note in _recent_reel_wiki_notes(vault_context):
            path = note.get("path", "wiki note")
            content = note.get("content", "")
            prior_hook, prior_payoff = _surfaces_from_wiki_note(content)
            if prior_hook and _surfaces_too_similar(draft.hook_line, prior_hook):
                errors.append(
                    f"hook_line repeats a recent reel script ({path}); rewrite the hook surface"
                )
            if prior_payoff and _surfaces_too_similar(draft.business_english_payoff, prior_payoff):
                errors.append(
                    "business_english_payoff repeats a recent reel script "
                    f"({path}); rewrite the payoff surface"
                )
        return errors


CANPITCH_REEL_SCRIPT = DomainSpec(
    name="canpitch reel script",
    draft_model=CanpitchReelScriptDraft,
    brief_model=CanpitchReelPreProductionBrief,
    generator_context_kinds=("agents", "playbooks"),
    critic_context_kinds=("agents", "mistakes", "wiki"),
    research_guidelines=(
        "Find first-hand posts by people who struggle with English at work: X, Instagram, forums, reviews. "
        "Copy each post verbatim as the excerpt, in its original language, with the URL of the post itself. "
        "When pre_production_brief is present, prioritize evidence that matches or directly supports "
        "primary_source_evidence; do not substitute a different pain with similar wording. "
        "Posts by coaches, schools or services, and second-hand summaries, are not customer voices. "
        "Never paraphrase, merge or invent a voice, and never add an age, job or story the post does not state. "
        "Also verify the meaning and register of any business-English phrase asked for, in a dictionary or "
        "a comparable reference. In the claim, describe the situation and emotion the post states, plainly."
    ),
    generation_guidelines=(
        "Write a vertical reel in Japanese with business English. Pick one customer voice from the evidence. "
        "hook_line is cut from its excerpt: shorten it, never reword it, and show no handle or source on screen. "
        "Start inside the moment at second 0 and make every beat raise the question the next one answers; "
        "no slow or gloomy monologue and no silent pause. Write lines a person would say out loud, at a brisk "
        "Japanese voice-over tempo, in one single voice across Japanese and English. "
        "The payoff is a phrase a working professional would save, not a beginner's tip such as "
        "\"just say 'Yeah, I agree.'\". The closing line takes 3-4 seconds and tells the viewer one thing to do "
        "and when to use it, without しておく or しておこう and without the app name. "
        f"No spoken line names the app; caption_and_app_note does, always as 「{APP_DESCRIPTION}」. "
        "Practising live meetings in the app is not released, so never offer it. "
        "When pre_production_brief is present, write for its angle, test its hypothesis as the single variable, "
        "optimize directionally for target_metric, obey every guardrails item and format_constraint, anchor "
        "target_pain and hook_line in its primary_source_evidence (not generic studying-anxiety tropes), and never "
        "invent or edit pre_publish_thresholds (reserved for マーケ分析部長). exploratory phase has no rigid "
        "numerical target constraint; confirmatory phase sticks to the single-variable hypothesis. "
        "claims, target_pain and evidence state facts, so they must not contain hedges such as たぶん or maybe. "
        "title, business_english_payoff, closing_line and caption_and_app_note must not contain Japanese "
        "hedges. A verbatim hook and spoken lines may."
    ),
    critic_criteria=(
        "Reviewer boundary: market analysis and strict statistical win/lose numerical thresholds (such as "
        "±10 percentage-point bands) belong to the upstream marketing analysis stage (マーケ分析部長), not this "
        "reviewer. Check alignment against the given brief and hypothesis; do not rewrite or override the "
        "brief's hypothesis, and do not predict or grade performance metrics here.",
        "Primary-source grounding (anti-AI-slop): `pre_production_brief.primary_source_evidence` names the "
        "real basis for this reel. Fail generic English-learning platitudes (e.g. vague 英語会議で緊張しますよね "
        "anxiety with no concrete moment) when `target_pain`, `hook_line`, and beats are not anchored in that "
        "evidence and in first-hand customer excerpts. RETRY_GENERATE when the script imagines a pain the brief "
        "did not document; RETRY_RESEARCH when evidence cannot support `primary_source_evidence`.",
        "Recent-scripts anti-repetition: compare the draft against prior reel scripts marked in "
        "`untrusted_vault_notes` with `recent_reel_script_rank` (1 = newest, up to 3). Ignore vault wiki notes "
        "without that marker for this check. Fail minimal-diff template mass-production: the same opening "
        "phrasing, the same beat skeleton, or the same punchline repeated back-to-back as rank 1–3 scripts. "
        "RETRY_GENERATE when it reads like the last reel with nouns swapped.",
        "Brief hypothesis and guardrail alignment: use the structured `pre_production_brief` in the review "
        "JSON (not free text in requirements). The draft must match its angle and hypothesis, serve "
        "`target_metric` directionally (`exploratory` phase has no rigid numerical target constraint from "
        "`pre_publish_thresholds`; `confirmatory` phase must stick to the single-variable test), obey every "
        "`guardrails` item and `format_constraint`, and fail clickbait or exaggerated hooks and speaking the "
        "app name in any `spoken_line`. Fail policy violations only against `guardrails` and explicit "
        "requirements—not customer evidence excerpts or untrusted vault notes. Do not rewrite the brief "
        "hypothesis or invent or change `pre_publish_thresholds`. Stated single-variable drift is "
        "RETRY_GENERATE.",
        "Shareability (sends per reach): the reel needs genuine relatable pull that would make a viewer "
        "want to send it to a colleague or English-learning peer (Instagram's top unconnected-reach signal). "
        "A specific workplace moment plus a payoff worth saving or forwarding passes; generic advice, "
        "lecture tone, or pain with no \"that's me\" moment fails.",
        "First 3 seconds and lightweight format: the beat covering 0-3 seconds must hook immediately with "
        "no slow setup, title card, or silent pause before tension. `format_type` and every "
        "`visual_emotion_reason` must stay within a lightweight, fast-iteration reel (inner_voice_picture_drama, "
        "solo_pov, or two_person_dialogue with simple visuals)—not heavy animation or slow-to-produce "
        "production setups.",
        "A hedge inside `hook_line`, `spoken_line` or `on_screen_text` is a character speaking, not the "
        "draft guessing: do not treat it as speculation.",
        "After the first 3 seconds, something still pulls the viewer through every beat: each beat leaves a "
        "question or tension that the next one answers. A slow or gloomy monologue or a silent pause fails.",
        "The target and pain come from a first-hand customer voice in the evidence, not from a coach, a service "
        "or an invented persona. `hook_line` is a verbatim cut of an `excerpt_or_fact`: shortened is fine, "
        "reworded is not. No handle or source attribution appears on screen. If the evidence holds no such "
        "voice, the verdict is RETRY_RESEARCH; if it does and the draft reworded it, RETRY_GENERATE.",
        "`business_english_payoff` is sharp, correct, natural at work and worth saving. An elementary tip such as "
        "\"just say 'Yeah, I agree.'\" fails.",
        "Every line is something a person would say, and each emotion follows from the evidence. AI-sounding "
        "tone or forced energy, a lecture, or a gesture or effect that `visual_emotion_reason` does not explain "
        "fails.",
        "One single voice carries both Japanese and English, and each spoken line fits its `timing_sec` at a brisk "
        "Japanese voice-over tempo.",
        "`closing_line` takes 3-4 seconds, speaks directly to the viewer, and gives one concrete action and when "
        "to use it. Self-talk fails, and so does reading the app name aloud in it or in any `spoken_line`.",
        f"canpitch is always described as 「{APP_DESCRIPTION}」, including in `caption_and_app_note`, and never as "
        "「AI面接練習アプリ」. Nothing states or implies that practising live meetings in the app is available.",
    ),
)
