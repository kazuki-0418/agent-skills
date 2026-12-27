"""Per-node vault_context kind filtering on DomainSpec."""

from __future__ import annotations

import copy

from tests.conftest import CANPITCH_BRIEF, PASS, Script, VALID_DRAFT
from workflow.nodes import critic_review_node, generate_node
from workflow.schemas import TECHNICAL_ARTICLE
from workflow.domains.canpitch_reel import CANPITCH_REEL_SCRIPT

VAULT_CONTEXT = [
    {"path": "AGENTS.md", "kind": "agents", "content": "agents body"},
    {"path": "playbooks/p.md", "kind": "playbooks", "content": "playbook body"},
    {"path": "mistakes/m.md", "kind": "mistakes", "content": "mistake body"},
    {"path": "wiki/w.md", "kind": "wiki", "content": "wiki body"},
]


def _base_state(**extra):
    return {
        "task": "Write a reel",
        "requirements": ["r1"],
        "vault_context": copy.deepcopy(VAULT_CONTEXT),
        "research_context": "",
        "evidence": [],
        "draft": VALID_DRAFT,
        "retry_count": 0,
        "max_retries": 3,
        **extra,
    }


def test_canpitch_generate_node_filters_vault_context_for_generator():
    generator = Script({})
    state = _base_state(pre_production_brief=CANPITCH_BRIEF)
    generate_node(state, generator=generator, domain=CANPITCH_REEL_SCRIPT)
    gen_state = generator.calls[0][0][0]
    kinds = {note["kind"] for note in gen_state["vault_context"]}
    assert kinds == {"agents", "playbooks"}


def test_canpitch_generate_node_does_not_mutate_state_vault_context():
    generator = Script({})
    state = _base_state(pre_production_brief=CANPITCH_BRIEF)
    before = copy.deepcopy(state["vault_context"])
    generate_node(state, generator=generator, domain=CANPITCH_REEL_SCRIPT)
    assert state["vault_context"] == before
    assert {note["kind"] for note in state["vault_context"]} == {
        "agents",
        "playbooks",
        "mistakes",
        "wiki",
    }


def test_canpitch_critic_receives_filtered_vault_notes():
    critic = Script(PASS)
    state = _base_state()
    critic_review_node(state, critic=critic, domain=CANPITCH_REEL_SCRIPT)
    vault_notes = critic.calls[0][1]["vault_notes"]
    assert {note["kind"] for note in vault_notes} == {"agents", "mistakes", "wiki"}


def test_technical_article_passes_full_vault_context_to_generator_and_critic():
    generator = Script(VALID_DRAFT)
    state = _base_state()
    generate_node(state, generator=generator, domain=TECHNICAL_ARTICLE)
    gen_state = generator.calls[0][0][0]
    assert gen_state["vault_context"] == VAULT_CONTEXT

    critic = Script(PASS)
    critic_review_node(state, critic=critic, domain=TECHNICAL_ARTICLE)
    assert critic.calls[0][1]["vault_notes"] == VAULT_CONTEXT