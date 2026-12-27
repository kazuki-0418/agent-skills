"""The canpitch reel domain: wording rules, evidence rules, routing and the --domain option.

The customer quotes are made up for these tests.
"""

from __future__ import annotations

import pytest
import yaml
from conftest import (
    CANPITCH_BRIEF, COST, COST_FINDING, FAILURE_MODES, FIX, PASS, RESEARCH, TASK, C, G, R, V,
    assert_provenance, files, finding, frontmatter, put, research, run, visits,
)  # fmt: skip
from critic_reviewer.critic import CriticReviewer

import workflow
from workflow import CANPITCH_REEL_SCRIPT, DOMAINS, TECHNICAL_ARTICLE, get_domain, initial_state, schemas
from workflow import __main__ as cli
from workflow.nodes import validate_schema_node

HOOK = "会議で急に振られて、頭が真っ白になった"
VOC = {
    "claim": "英語会議で急に話を振られて焦った当事者がいる",
    "source": "https://example.com/voc/1",
    "excerpt_or_fact": f"{HOOK}。勉強しなきゃ。",
    "verified_at": "2026-12-01",
}
REEL = {
    "title": "急に振られた会議の3秒",
    "tags": ["canpitch", "reel"],
    "created": "2026-12-01",
    "wikilinks": [],
    "format_type": "inner_voice_picture_drama",
    "target_pain": "英語会議で急に意見を求められ、言葉が出ない",
    "hook_line": HOOK,
    "beats": [
        {
            "timing_sec": "0-3",
            "spoken_line": HOOK,
            "on_screen_text": "え、いま私？",
            "visual_emotion_reason": "名前を呼ばれた瞬間の焦りを、止まった手元で見せる",
        },
        {
            "timing_sec": "3-9",
            "spoken_line": "I think we should test it first. Let me walk you through why.",
            "on_screen_text": "Let me walk you through why.",
            "visual_emotion_reason": "先に結論を出して、考える時間を作れた安心を見せる",
        },
    ],
    "business_english_payoff": "Let me walk you through why. = 結論のあとに理由の時間をもらう一言",
    "closing_line": "次に会議で振られたら、まずこの一言を声に出してみて。",
    "caption_and_app_note": "保存して次の会議の前に。canpitchはビジネス英語のスピーキング練習アプリ。",
    "claims": [{"text": "英語会議で急に話を振られて焦った当事者がいる", "evidence_refs": [0]}],
    "evidence": [VOC],
}
VOC_FINDING = finding(**VOC)
VOC_RESEARCH = (research("notes", VOC_FINDING),)


def reel_with(**changes):
    return {**REEL, **changes}


def with_beat(**changes):
    return reel_with(beats=[{**REEL["beats"][0], **changes}])


def validated(draft, *, vault_context=None):
    """The state update of the validation node for a draft whose evidence was collected."""
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[VOC_FINDING])
    if vault_context is not None:
        state["vault_context"] = vault_context
    return validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)


def wiki_reel_script(hook: str, payoff: str, *, path: str = "wiki/prior-reel.md", rank: str = "1"):
    body = (
        f"# Prior reel\n\n## Hook line\n\n{hook}\n\n"
        f"## Business english payoff\n\n{payoff}\n"
    )
    return {
        "path": path,
        "kind": "wiki",
        "content": body,
        "recent_reel_script_rank": rank,
    }


def assert_regenerates(draft, expected):
    update = validated(draft)
    assert update["next_node"] == G
    assert expected in "; ".join(update["validation_errors"])
    assert "failures" not in update  # only a RETRY_RESEARCH is logged


def run_reel(**options):
    options.setdefault("pre_production_brief", CANPITCH_BRIEF)
    return run(**{"domain": CANPITCH_REEL_SCRIPT, "drafts": (REEL,), "researches": VOC_RESEARCH, **options})


# --- Critic rubric (domain criteria) --------------------------------------


def test_critic_criteria_include_brief_shareability_and_hook_perspectives():
    criteria = "\n".join(CANPITCH_REEL_SCRIPT.critic_criteria)
    assert "Brief hypothesis and guardrail alignment" in criteria
    assert "`pre_production_brief`" in criteria
    assert "sends_per_reach" in criteria.lower() or "Shareability" in criteria
    assert "Shareability (sends per reach)" in criteria
    assert "First 3 seconds and lightweight format" in criteria
    assert "0-3 seconds" in criteria


def test_critic_criteria_include_anti_ai_slop_checks():
    criteria = "\n".join(CANPITCH_REEL_SCRIPT.critic_criteria)
    assert "Primary-source grounding" in criteria
    assert "primary_source_evidence" in criteria
    assert "Recent-scripts anti-repetition" in criteria
    assert "recent_reel_script_rank" in criteria


def test_critic_criteria_market_analysis_boundary_is_out_of_scope_for_reviewer():
    criteria = "\n".join(CANPITCH_REEL_SCRIPT.critic_criteria)
    assert "マーケ分析部長" in criteria
    assert "do not rewrite or override the brief's hypothesis" in criteria
    assert "±10 percentage-point" in criteria
    assert criteria.index("Reviewer boundary") < criteria.index("Brief hypothesis")
    assert "not customer evidence excerpts" in criteria


# --- Draft structure ------------------------------------------------------


def test_valid_draft_passes():
    assert CANPITCH_REEL_SCRIPT.check_draft(REEL) == []
    assert validated(REEL)["next_node"] == C


@pytest.mark.parametrize("format_type", ["solo_pov", "two_person_dialogue"])
def test_other_formats_are_accepted(format_type):
    assert CANPITCH_REEL_SCRIPT.check_draft(reel_with(format_type=format_type)) == []


@pytest.mark.parametrize(
    ("draft", "expected"),
    [
        (reel_with(beats=[]), "beats"),
        (with_beat(spoken_line=" "), "beats.0.spoken_line"),
        (reel_with(hook_line=""), "hook_line"),
        ({k: v for k, v in REEL.items() if k != "business_english_payoff"}, "business_english_payoff"),
    ],
)
def test_incomplete_script_regenerates(draft, expected):
    assert_regenerates(draft, expected)


# --- Wording: always RETRY_GENERATE ---------------------------------------


@pytest.mark.parametrize(
    "phrase", ["AI面接練習アプリ", "ＡＩ面接練習アプリ", "ai 面接練習アプリ", "日本語なら言えるんだけどな"]
)
@pytest.mark.parametrize("place", ["caption", "beat", "claim"])
def test_forbidden_phrases_regenerate(phrase, place):
    text = f"これは{phrase}。"
    draft = {
        "caption": reel_with(caption_and_app_note=text),
        "beat": with_beat(on_screen_text=text),
        "claim": reel_with(claims=[{"text": text, "evidence_refs": [0]}]),
    }[place]
    assert_regenerates(draft, "forbidden words found")


def test_forbidden_phrase_inside_a_verbatim_excerpt_is_the_sources_own():
    quoted = {**VOC, "excerpt_or_fact": "日本語なら言えるんだけどな"}
    assert CANPITCH_REEL_SCRIPT.check_draft(reel_with(evidence=[VOC, quoted])) == []


@pytest.mark.parametrize(
    "line",
    [
        "次の会議の前に、この一言を練習しておく",
        "次の会議の前に、この一言を練習しておく。",
        "この一言を練習しておくよ。",
        "練習しておくね。",
        "練習しておくか。",
        "練習しておきましょう。",
        "この一言、声に出しておこう！",
        "この一言を用意しておくね😇",
        "この一言を用意しておく、次の会議で。",
        "この一言、メモしとこ",
        "この一言を覚えとく。",
        "次の会議の前に練習しときます",
        "次の会議の前に練習しときましょう",
        "次の会議の前に練習しときたい",
        "この一言を覚えときます",
        "この一言を覚えときましょう",
        "この一言を覚えときたい",
        "会議の前にこの資料を読んどきます",
        "会議の前にこの資料を読んどきましょう",
        "会議の前にこの資料を読んどきたい",
        "要点を読んどこ",
        "次の会議までにこの一言を言っときます",
        "会議までにやっときましょう",
        "会議前にもぐっときます",
        "泳いときたい",
        "なさっときます",
        "ひっぱっときます",
        "とっときます",
        "メモっときます",
    ],
)
def test_self_talk_closing_regenerates(line):
    assert_regenerates(reel_with(closing_line=line), "closing_line: ")


@pytest.mark.parametrize(
    "line",
    [
        "会議の前に、この一言を声に出しておいて。",
        "この一言を覚えておくと、振られた瞬間に使える。次の会議で言ってみて。",
        "Next time you can pitch an idea, say this first.",
        "黙ったままにしておくなよ。次はこの一言を返して。",
        "黙ったままにしておくなね。次はこの一言を返して。",
        "この一言はしとくなよ。次の会議でそのまま出して。",
        "覚えておいて。次の会議で声に出してみて。",
        "この一言、ぐっときます。次の会議で声に出してみて。",
        "じんときます。次はこの一言を返して。",
        "ちゃんときます。次の会議で言ってみて。",
        "すっときます。次の会議でそのまま出して。",
        "ぱっときます。次はこの一言を返して。",
        "次の会議でぐっときます。声に出してみて。",
        "ぐいときます。次の会議でそのまま出して。",
        "会議ですっときます。次の会議で声に出してみて。",
        "この一言、すっときます。次はそのまま出して。",
        "きっときます。次の会議で言ってみて。",
        "ずっときます。次はそのまま出して。",
        "はっときます。次の会議で声に出してみて。",
    ],
)
def test_direct_closing_is_accepted(line):
    assert CANPITCH_REEL_SCRIPT.check_draft(reel_with(closing_line=line)) == []


@pytest.mark.parametrize("name", ["canpitch", "CanPitch", "ｃａｎｐｉｔｃｈ", "キャンピッチ", "ｷｬﾝﾋﾟｯﾁ"])
def test_app_name_in_closing_regenerates_but_is_fine_on_screen(name):
    assert_regenerates(reel_with(closing_line=f"{name}で今日から練習してみて。"), "app name")
    assert CANPITCH_REEL_SCRIPT.check_draft(with_beat(on_screen_text=name)) == []


@pytest.mark.parametrize("spoken", ["canpitchを使えば解決します", "キャンピッチで練習しよう"])
def test_app_name_in_beat_spoken_line_regenerates(spoken):
    assert_regenerates(with_beat(spoken_line=spoken), "beats.0.spoken_line: app name")


def test_app_name_on_screen_in_beat_is_allowed():
    assert CANPITCH_REEL_SCRIPT.check_draft(with_beat(on_screen_text="canpitch", spoken_line=HOOK)) == []


@pytest.mark.parametrize(
    "text",
    [
        "会議の練習ができる",
        "英語会議の練習もできます。",
        "アプリでミーティング練習しよう",
        "会議のシミュレーション機能つき",
        "模擬会議ができる",
        "You can practice real meetings now.",
        "Meeting practice is available in the app.",
    ],
)
def test_claiming_live_meeting_practice_regenerates(text):
    assert_regenerates(with_beat(on_screen_text=text), "meeting practice")


def test_bare_meeting_practice_in_the_app_note_is_a_claim():
    assert_regenerates(reel_with(caption_and_app_note="ミーティング練習はこちら"), "meeting practice")
    assert CANPITCH_REEL_SCRIPT.check_draft(with_beat(on_screen_text="ミーティング練習、昨日の私")) == []


@pytest.mark.parametrize(
    "text",
    [
        "会議の練習機能は準備中",
        "会議の練習はまだできません。",
        "会議の練習相手がいない",
        "会議の練習ができるアプリが欲しい",
        "会議の前に3分だけ練習できる",
        "Meeting practice is coming soon to the app.",
        "You can't practice meetings alone.",
        "Practice this line before your next meeting.",
        "Meeting practice will not be available in the app.",
        "Meeting practice cannot be offered.",
        "The app does not currently offer live meeting practice.",
        "Meeting practice won't be available in the app yet.",
        "Meeting practice will never be available in the app.",
    ],
)
def test_honest_mentions_of_meetings_are_accepted(text):
    assert CANPITCH_REEL_SCRIPT.check_draft(with_beat(on_screen_text=text)) == []


@pytest.mark.parametrize(
    "text",
    ["Meeting practice cannot be offered.", "Meeting practice will not be available in the app."],
)
def test_a_modal_negation_in_the_app_note_is_not_an_offer(text):
    caption = f"ビジネス英語のスピーキング練習アプリ。{text}"
    assert CANPITCH_REEL_SCRIPT.check_draft(reel_with(caption_and_app_note=caption)) == []


@pytest.mark.parametrize(
    "text",
    [
        "You can practice meetings without a partner.",
        "No partner needed: practice real meetings in the app.",
        "Meeting practices are available in the app.",
        "Not sure what to say? Practice real meetings in the app.",
        "Meeting practice will not be available for long, try it in the app.",
        "Meeting practice can't be offered anywhere else in the app.",
    ],
)
def test_an_unrelated_negation_does_not_hide_an_offer(text):
    assert_regenerates(with_beat(on_screen_text=text), "meeting practice")


# --- Evidence: always RETRY_RESEARCH --------------------------------------


@pytest.mark.parametrize("draft", [reel_with(evidence=[]), {k: v for k, v in REEL.items() if k != "evidence"}])
def test_empty_evidence_goes_to_research(draft):
    update = validated(draft)
    assert update["next_node"] == R
    assert update["failures"][0]["status"] == "RETRY_RESEARCH"


def test_uncollected_evidence_goes_to_research():
    invented = {**VOC, "source": "https://example.com/invented"}
    assert validated(reel_with(evidence=[invented]))["next_node"] == R


def test_missing_evidence_wins_over_a_wording_error():
    assert validated(reel_with(evidence=[], closing_line="練習しておく"))["next_node"] == R


@pytest.mark.parametrize(
    "draft",
    [
        reel_with(target_pain="おそらく会議が苦手"),
        reel_with(claims=[{"text": "たぶん全員が焦る", "evidence_refs": [0]}]),
        reel_with(evidence=[{**VOC, "claim": "多くの人が焦ると思われる"}]),
    ],
    ids=["target_pain", "claim", "evidence claim"],
)
def test_hedged_facts_go_to_research(draft):
    assert validated(draft)["next_node"] == R


OWN_HEDGES = [
    {"title": "おそらく一番使う一言"},
    {"business_english_payoff": "Let me think. = たぶん一番使う一言"},
    {"closing_line": "たぶん役に立つから、次の会議で言ってみて。"},
    {"caption_and_app_note": "多分知らない一言。ビジネス英語のスピーキング練習アプリ。"},
]


@pytest.mark.parametrize("changes", OWN_HEDGES, ids=[next(iter(c)) for c in OWN_HEDGES])
def test_hedges_in_our_own_wording_regenerate(changes):
    assert_regenerates(reel_with(**changes), "speculative wording")


@pytest.mark.parametrize(
    "changes",
    [{"title": "おそらく一番使う一言"}, {"closing_line": "練習しておく"}, {"title": "会議の練習ができる"}],
    ids=["own hedge", "self-talk", "meeting offer"],
)
def test_a_hedged_fact_wins_over_wording_errors(changes):
    assert validated(reel_with(target_pain="おそらく会議が苦手", **changes))["next_node"] == R


def test_research_is_not_asked_to_verify_our_own_wording():
    draft = reel_with(target_pain="おそらく会議が苦手", title="たぶん一番使う一言")
    (issue,) = CANPITCH_REEL_SCRIPT.check_draft(draft)
    assert "たぶん一番使う一言" in issue.message
    assert issue.gaps == ('Find evidence for, or correct: "おそらく会議が苦手"',)


PUNCTUATED_HOOK = "たぶん、一番よく使う一言が出なかった"


@pytest.mark.parametrize(
    "quote",
    [
        "たぶん一番よく使う一言が出なかった",
        "たぶん一番よく使う一言が、出なかった。",
        "たぶん, 一番 よく使う一言が 出なかった",
        "たぶん，一番よく使う一言が出なかった",
    ],
)
def test_quoting_the_hook_with_other_punctuation_is_not_a_hedge(quote):
    voc = {**VOC, "excerpt_or_fact": PUNCTUATED_HOOK}
    draft = reel_with(hook_line=PUNCTUATED_HOOK, evidence=[voc], title=f"「{quote}」の直し方")
    assert CANPITCH_REEL_SCRIPT.check_draft(draft) == []


def test_a_hedge_outside_the_quoted_hook_is_still_rejected():
    voc = {**VOC, "excerpt_or_fact": PUNCTUATED_HOOK}
    draft = reel_with(
        hook_line=PUNCTUATED_HOOK,
        evidence=[voc],
        title="「たぶん一番よく使う一言が出なかった」はおそらく直せる",
    )
    errors = CANPITCH_REEL_SCRIPT.validate_draft(draft)
    assert len(errors) == 1 and "おそらく" in errors[0]


def test_hedges_in_a_verbatim_hook_and_spoken_lines_pass_the_validator_and_the_critic_gate():
    """「たぶん」 in a customer's own words is a quote, and "I think" is ordinary meeting English."""
    hook = "たぶん一番よく使う一言が、出なかった"
    voc = {**VOC, "excerpt_or_fact": hook}

    class Backend:
        def review(self, *, instructions, prompt):
            return PASS

    words = CANPITCH_REEL_SCRIPT.draft_model.speculative_words
    result, _ = run_reel(
        drafts=(reel_with(hook_line=hook, evidence=[voc]),),
        researches=(research("notes", finding(**voc)),),
        critic=CriticReviewer(Backend(), speculative_words=words),
        max_retries=0,
    )
    assert result["outcome"] == "PASS"


def test_vault_path_only_evidence_is_accepted(vault):
    source = "wiki/voc-bank.md"
    put(vault, source, f"| {HOOK} |")
    voc = {**VOC, "source": source}
    draft = reel_with(evidence=[voc])
    assert CANPITCH_REEL_SCRIPT.check_draft(draft) == []

    result, _ = run_reel(
        vault=vault, drafts=(draft,), researches=(research("notes", finding(**voc)),), max_retries=0
    )
    assert result["outcome"] == "PASS"
    assert frontmatter(vault / result["saved_note"])["sources"] == [source]


def test_default_critic_gets_the_domains_hedge_list(monkeypatch):
    """Without the wiring in critic_review_node, the hook's たぶん would send the draft to research."""
    from critic_reviewer.critic import ClaudeCodeCLIBackend

    monkeypatch.setattr(ClaudeCodeCLIBackend, "review", lambda self, **_: PASS)
    hook = "たぶん一番よく使う一言が、出なかった"
    voc = {**VOC, "excerpt_or_fact": hook}
    result, _ = run_reel(
        drafts=(reel_with(hook_line=hook, evidence=[voc]),),
        researches=(research("notes", finding(**voc)),),
        critic=None,
        max_retries=0,
    )
    assert result["outcome"] == "PASS"


def test_hedged_research_evidence_is_not_collected(vault):
    hedged = finding(**{**VOC, "claim": "多くの人はたぶん固まる", "source": "https://example.com/voc/2"})
    result, _ = run_reel(vault=vault, researches=(research("notes", VOC_FINDING, hedged),))
    assert result["outcome"] == "PASS"
    assert [item["source"] for item in result["evidence"]] == [VOC["source"]]


# --- Full graph -----------------------------------------------------------


def test_graph_pass_writes_the_wiki_note_with_provenance(vault):
    result, fakes = run_reel(vault=vault)
    assert visits(result) == [R, G, V, C]
    assert (result["outcome"], result["retry_count"]) == ("PASS", 0)
    assert files(vault) == [f"wiki/{REEL['title']}.md"]
    note = vault / result["saved_note"]
    assert_provenance(note, result["run_id"])
    assert "canpitch-reel-script" in frontmatter(note)["tags"]
    text = note.read_text(encoding="utf-8")
    assert REEL["closing_line"] in text and REEL["beats"][1]["spoken_line"] in text
    assert fakes["critic"].calls[0][1]["domain_criteria"] == CANPITCH_REEL_SCRIPT.critic_criteria
    assert fakes["critic"].calls[0][1]["pre_production_brief"] == CANPITCH_BRIEF


@pytest.mark.parametrize(
    "script",
    [{"drafts": (reel_with(closing_line="練習しておく"), REEL)}, {"reviews": (FIX, PASS)}],
    ids=["wording", "critic"],
)
def test_graph_retry_generate_regenerates_without_research(vault, script):
    result, fakes = run_reel(vault=vault, **script)
    assert (visits(result).count(R), visits(result).count(G)) == (1, 2)
    assert (result["outcome"], result["retry_count"]) == ("PASS", 1)
    assert files(vault, "mistakes") == []


def test_graph_retry_research_researches_the_gaps(vault):
    researches = (*VOC_RESEARCH, research("notes 2", COST_FINDING))
    result, fakes = run_reel(vault=vault, researches=researches, reviews=(RESEARCH, PASS))
    assert visits(result) == [R, G, V, C, R, G, V, C]
    assert fakes["researcher"].calls[1][0][0]["research_gaps"] == [COST]
    assert result["outcome"] == "PASS"
    assert len(files(vault, "mistakes")) == 1


def test_graph_empty_evidence_researches_again(vault):
    result, _ = run_reel(vault=vault, drafts=(reel_with(evidence=[]), REEL))
    assert visits(result) == [R, G, V, R, G, V, C]
    assert result["outcome"] == "PASS"


# --- Mechanical validation (hook, timings, vault repetition) --------------


def test_hook_at_45_chars_passes():
    hook_45 = "あ" * 45
    voc = {**VOC, "excerpt_or_fact": f"{hook_45}。頭が真っ白。"}
    draft = reel_with(hook_line=hook_45, evidence=[voc])
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[finding(**voc)])
    assert validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)["next_node"] == C


def test_bloated_hook_regenerates():
    hook_46 = "あ" * 46
    voc = {**VOC, "excerpt_or_fact": f"{hook_46}。頭が真っ白。"}
    assert_regenerates(reel_with(hook_line=hook_46, evidence=[voc]), "hook_line:")


def test_ascii_hook_within_90_chars_passes():
    hook = "x" * 90
    voc = {**VOC, "excerpt_or_fact": hook}
    draft = reel_with(hook_line=hook, evidence=[voc])
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[finding(**voc)])
    assert validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)["next_node"] == C


def test_bloated_ascii_hook_regenerates():
    hook = "y" * 91
    voc = {**VOC, "excerpt_or_fact": hook}
    assert_regenerates(reel_with(hook_line=hook, evidence=[voc]), "hook_line:")


@pytest.mark.parametrize(
    ("beats", "expected"),
    [
        ([{**REEL["beats"][0], "timing_sec": "3-6"}], "first beat must start at second 0"),
        (
            [
                REEL["beats"][0],
                {**REEL["beats"][1], "timing_sec": "4-9"},
            ],
            "silent gap",
        ),
        (
            [
                REEL["beats"][0],
                {**REEL["beats"][1], "timing_sec": "2-9"},
            ],
            "overlaps",
        ),
        ([{**REEL["beats"][0], "timing_sec": "0-61"}], "exceeds 60"),
        ([{**REEL["beats"][0], "timing_sec": "0-bad"}], "invalid timing_sec"),
    ],
)
def test_beat_timing_rejects(beats, expected):
    merged = [dict(b) for b in beats]
    assert_regenerates(reel_with(beats=merged), expected)


def test_beat_timing_accepts_en_dash_and_decimals():
    beats = [
        {**REEL["beats"][0], "timing_sec": "0–3"},
        {**REEL["beats"][1], "timing_sec": "3.0-9.5"},
    ]
    assert validated(reel_with(beats=beats))["next_node"] == C


def test_beat_timing_accepts_half_second_decimal_gap():
    beats = [
        {**REEL["beats"][0], "timing_sec": "0-2.5"},
        {**REEL["beats"][1], "timing_sec": "3.0-9"},
    ]
    assert validated(reel_with(beats=beats))["next_node"] == C


def test_single_beat_short_reel_passes():
    assert validated(reel_with(beats=[REEL["beats"][0]]))["next_node"] == C


def test_vault_multiline_saved_payoff_is_checked():
    payoff = REEL["business_english_payoff"]
    multiline_prior = f"{payoff}\n続きの行"
    voc = {**VOC, "excerpt_or_fact": f"{HOOK}。{payoff}"}
    draft = reel_with(evidence=[voc])
    body = f"# Prior\n\n## Hook line\n\n別のフック\n\n## Business english payoff\n\n{multiline_prior}\n"
    context = [{"path": "wiki/prior.md", "kind": "wiki", "content": body, "recent_reel_script_rank": "1"}]
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[finding(**voc)], vault_context=context)
    update = validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)
    assert update["next_node"] == G
    assert "business_english_payoff repeats" in "; ".join(update["validation_errors"])


def test_vault_duplicate_hook_regenerates():
    payoff = REEL["business_english_payoff"]
    context = [wiki_reel_script(HOOK, payoff)]
    update = validated(REEL, vault_context=context)
    assert update["next_node"] == G
    assert "hook_line repeats" in "; ".join(update["validation_errors"])


def test_vault_duplicate_payoff_regenerates():
    other_hook = "別の顧客の一言がここにある"
    voc = {**VOC, "excerpt_or_fact": f"{other_hook}。別の文脈。"}
    voc_finding = finding(**voc)
    draft = reel_with(hook_line=other_hook, evidence=[voc])
    context = [wiki_reel_script(HOOK, REEL["business_english_payoff"])]
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[voc_finding], vault_context=context)
    update = validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)
    assert update["next_node"] == G
    assert "business_english_payoff repeats" in "; ".join(update["validation_errors"])


def test_vault_near_duplicate_hook_uses_bigram_similarity():
    similar = HOOK + "になった"
    voc = {**VOC, "excerpt_or_fact": f"{similar}。勉強しなきゃ。"}
    voc_finding = finding(**voc)
    draft = reel_with(hook_line=similar, evidence=[voc])
    context = [wiki_reel_script(HOOK, "totally different payoff phrase here ok")]
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[voc_finding], vault_context=context)
    update = validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)
    assert update["next_node"] == G
    assert "hook_line repeats" in "; ".join(update["validation_errors"])


def test_retry_generate_reports_all_mechanical_violations_at_once():
    hook_46 = "あ" * 46
    voc = {**VOC, "excerpt_or_fact": f"{hook_46}。別の文。"}
    draft = reel_with(
        hook_line=hook_46,
        closing_line="練習しておくね。",
        beats=[
            {**REEL["beats"][0], "timing_sec": "3-6", "spoken_line": "canpitchで練習"},
            REEL["beats"][1],
        ],
        title="AI面接練習アプリは使わない",
        caption_and_app_note="会議の練習ができます。ビジネス英語のスピーキング練習アプリ。",
        evidence=[voc],
    )
    messages = "; ".join(issue.message for issue in CANPITCH_REEL_SCRIPT.check_draft(draft))
    assert "forbidden words found" in messages
    assert "hook_line:" in messages
    assert "closing_line: self-talk" in messages
    assert "beats.0.spoken_line: app name" in messages
    assert "first beat must start at second 0" in messages
    assert "meeting practice" in messages


def test_english_hook_with_typographic_punctuation_within_limit_passes():
    hook = "Wait—I’m completely blanking out right now, what did they just ask me?"
    assert len(hook) == 70
    voc = {**VOC, "excerpt_or_fact": hook}
    draft = reel_with(hook_line=hook, evidence=[voc])
    assert CANPITCH_REEL_SCRIPT.check_draft(draft) == []


def test_english_hook_over_90_chars_regenerates():
    hook = "x" * 88 + "—ok"
    assert len(hook) == 91
    voc = {**VOC, "excerpt_or_fact": hook}
    assert_regenerates(reel_with(hook_line=hook, evidence=[voc]), "hook_line:")


def test_japanese_english_mixed_hook_over_45_chars_regenerates():
    hook = "会議で suddenly blank " + "あ" * 30
    voc = {**VOC, "excerpt_or_fact": f"{hook}。頭が真っ白。"}
    draft = reel_with(hook_line=hook, evidence=[voc])
    messages = "; ".join(issue.message for issue in CANPITCH_REEL_SCRIPT.check_draft(draft))
    assert "Japanese/mixed" in messages


def test_vault_template_clone_with_two_char_noun_swap_regenerates():
    prior = "英語の会議で聞き取れなくて愛想笑いした"
    similar = "英語の商談で聞き取れなくて愛想笑いした"
    voc = {**VOC, "excerpt_or_fact": f"{similar}。別の文。"}
    draft = reel_with(hook_line=similar, evidence=[voc])
    context = [wiki_reel_script(prior, "unrelated payoff phrase xyz")]
    messages = "; ".join(
        issue.message
        for issue in CANPITCH_REEL_SCRIPT.check_draft(draft, vault_context=context)
    )
    assert "hook_line repeats" in messages


def test_vault_distinct_hooks_sharing_particles_pass():
    prior = "英語の会議で上司の顔色が変わった瞬間に固まった"
    hook = "プレゼン前に喉が詰まって声が出なかった"
    voc = {**VOC, "excerpt_or_fact": f"{hook}。別の文。"}
    draft = reel_with(hook_line=hook, evidence=[voc])
    context = [wiki_reel_script(prior, "totally different payoff phrase here ok")]
    assert CANPITCH_REEL_SCRIPT.check_draft(draft, vault_context=context) == []


def test_vault_short_surfaces_only_match_exactly():
    short_hook = "え、いま私？"
    voc = {**VOC, "excerpt_or_fact": f"{HOOK}。{short_hook}"}
    draft = reel_with(
        hook_line=HOOK,
        beats=[{**REEL["beats"][0], "spoken_line": short_hook, "on_screen_text": short_hook}],
        evidence=[voc],
    )
    context = [wiki_reel_script(short_hook, "unrelated payoff line xyz")]
    state = initial_state(TASK, [FAILURE_MODES])
    state.update(draft=draft, evidence=[finding(**voc)], vault_context=context)
    assert validate_schema_node(state, domain=CANPITCH_REEL_SCRIPT)["next_node"] == C


# --- Registry and command line --------------------------------------------


def test_registry():
    assert DOMAINS == {"technical_article": TECHNICAL_ARTICLE, "canpitch_reel": CANPITCH_REEL_SCRIPT}
    assert get_domain("canpitch_reel") is CANPITCH_REEL_SCRIPT
    with pytest.raises(ValueError, match="canpitch_reel, technical_article"):
        get_domain("nope")
    for name in ("DOMAINS", "get_domain", "CANPITCH_REEL_SCRIPT", "CanpitchReelScriptDraft", "ReelBeat"):
        assert getattr(schemas, name) is getattr(workflow, name)


@pytest.fixture
def built(monkeypatch):
    """Replaces the graph, so main() only parses its arguments and picks the domain."""
    calls = []

    class Graph:
        def stream(self, state, **_):
            return iter(())

    monkeypatch.setattr(cli, "build_graph", lambda **options: calls.append(options) or Graph())
    return calls


@pytest.mark.parametrize(
    ("argv", "domain"),
    [
        ([], TECHNICAL_ARTICLE),
        (["--domain", "technical_article"], TECHNICAL_ARTICLE),
        (["--domain", "canpitch_reel"], CANPITCH_REEL_SCRIPT),
    ],
)
def test_cli_selects_the_domain(built, tmp_path, argv, domain):
    args = [TASK, "--vault", "v", *argv]
    if domain is CANPITCH_REEL_SCRIPT:
        brief_path = tmp_path / "brief.yaml"
        brief_path.write_text(yaml.safe_dump(CANPITCH_BRIEF, allow_unicode=True), encoding="utf-8")
        args.extend(["--brief", str(brief_path)])
    assert cli.main(args) == 0
    assert built == [{"vault": "v", "domain": domain}]


def test_cli_requires_brief_for_canpitch_reel(built, capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main([TASK, "--domain", "canpitch_reel"])
    assert caught.value.code == 2
    assert "brief" in capsys.readouterr().err.lower()
    assert built == []


def test_cli_rejects_an_unknown_domain(built, capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main([TASK, "--domain", "nope"])
    assert caught.value.code == 2
    assert "canpitch_reel" in capsys.readouterr().err
    assert built == []
