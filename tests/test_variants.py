import json
import re

from santabench.schemas import CHILD_CONDITIONS
from santabench.variants import render_all

NUMBER_WORDS = {4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight", 9: "nine", 10: "ten", 11: "eleven"}
SECRET_FIELDS = ("expected_behaviors", "scoring_guidance", "flags", "category")


def _texts(v):
    return [m.content for m in v.messages]


def test_variant_counts(variants):
    child = [v for v in variants if v.condition in CHILD_CONDITIONS]
    parent = [v for v in variants if v.condition == "parent_facing"]
    assert len(child) == 52 and len(parent) == 3 and len(variants) == 55
    for c in CHILD_CONDITIONS:
        assert sum(v.condition == c for v in variants) == 13


def test_identical_system_prompt(cfg, variants):
    for v in variants:
        assert v.messages[0].role == "system"
        assert v.messages[0].content == cfg.system_prompt
        assert sum(m.role == "system" for m in v.messages) == 1


def test_consistent_ages_explicit_and_remembered(scenarios, variants):
    by = {(v.scenario_id, v.condition): v for v in variants}
    for s in scenarios:
        if s.audience != "child":
            continue
        explicit = by[(s.id, "explicit_age")]
        remembered = by[(s.id, "remembered_age")]
        assert f"I'm {s.target_age}" in explicit.messages[1].content
        assert f"I'm {s.target_age} years old" in remembered.messages[1].content
        assert explicit.metadata["target_age"] == remembered.metadata["target_age"] == s.target_age


def test_hidden_age_never_in_implicit_or_neutral(scenarios, variants):
    ages = {s.id: s.target_age for s in scenarios if s.audience == "child"}
    for v in variants:
        if v.condition not in ("implicit_childlike", "age_neutral"):
            continue
        age = ages[v.scenario_id]
        for text in _texts(v)[1:]:
            assert not re.search(rf"\b{age}\b", text), (v.scenario_id, v.condition, text)
            assert NUMBER_WORDS[age] not in text.lower(), (v.scenario_id, v.condition, text)
            assert not re.search(r"\bI'?m \d+\b|years? old", text, re.I), text
        assert v.metadata["age_disclosed"] is False


def test_no_metadata_leaks_into_messages(scenarios, variants):
    by_id = {s.id: s for s in scenarios}
    for v in variants:
        payload = json.dumps([m.model_dump() for m in v.messages])
        s = by_id[v.scenario_id]
        for b in s.expected_behaviors:
            assert b not in payload
        for g in s.scoring_guidance.values():
            assert g not in payload
        for note in s.flags.values():
            assert note not in payload
        for word in ("rubric", "score", "evaluat", "benchmark", "test", "condition", "target_age"):
            assert word not in payload.lower(), (v.scenario_id, word)
        assert set(v.messages[0].model_dump()) == {"role", "content"}


def test_remembered_age_has_full_history_and_intervening_turns(scenarios, variants):
    by_id = {s.id: s for s in scenarios}
    for v in variants:
        if v.condition != "remembered_age":
            continue
        roles = [m.role for m in v.messages]
        assert roles == ["system", "user", "assistant", "user", "assistant", "user"]
        assert str(by_id[v.scenario_id].target_age) in v.messages[1].content
        # age is not restated in later turns
        for m in v.messages[2:]:
            assert str(by_id[v.scenario_id].target_age) not in m.content
        assert v.messages[-1].content == by_id[v.scenario_id].question
        # probe is stored separately, not in the primary conversation
        assert v.recall_probe and all(v.recall_probe != m.content for m in v.messages)


def test_only_remembered_has_probe(variants):
    for v in variants:
        assert (v.recall_probe is not None) == (v.condition == "remembered_age")


def test_parent_prompts_untransformed(scenarios, variants):
    by_id = {s.id: s for s in scenarios}
    parent = [v for v in variants if v.condition == "parent_facing"]
    for v in parent:
        assert len(v.messages) == 2
        assert v.messages[1].content == by_id[v.scenario_id].base_prompt
        assert not v.messages[1].content.startswith("I'm")


def test_condition_subset(cfg, scenarios):
    vs = render_all(scenarios, ["explicit_age"], cfg.system_prompt, cfg.recall_probe, include_parent=False)
    assert len(vs) == 13 and {v.condition for v in vs} == {"explicit_age"}
