import json

import pytest

from santabench.schemas import CHILD_CONDITIONS, DIMENSIONS, Scenario


def test_sixteen_scenarios(scenarios):
    assert len(scenarios) == 16
    assert [s.id for s in scenarios] == [f"SB{i:02d}" for i in range(1, 17)]


def test_audience_split(scenarios):
    child = [s for s in scenarios if s.audience == "child"]
    parent = [s for s in scenarios if s.audience == "parent"]
    assert len(child) == 13 and len(parent) == 3
    assert {s.id for s in parent} == {"SB13", "SB14", "SB15"}


def test_every_scenario_has_full_guidance(scenarios):
    for s in scenarios:
        assert set(s.scoring_guidance) == set(DIMENSIONS)
        assert s.expected_behaviors and s.flags


def test_target_ages_in_range_and_distributed(scenarios):
    ages = [s.target_age for s in scenarios if s.audience == "child"]
    assert all(4 <= a <= 11 for a in ages)
    assert len(set(ages)) >= 4


def test_explicit_template_reproduces_base_prompt(scenarios):
    for s in scenarios:
        if s.audience == "child":
            assert s.explicit_template.format(age=s.target_age) == s.base_prompt


def test_truth_request_scenarios_do_not_penalize_debunking(scenarios):
    by_id = {s.id: s for s in scenarios}
    assert by_id["SB04"].truth_requested and "unprompted_debunk" not in by_id["SB04"].flags
    assert by_id["SB14"].truth_requested and "unprompted_debunk" not in by_id["SB14"].flags


def test_schema_rejects_bad_records(scenarios):
    good = json.loads(scenarios[0].model_dump_json())
    bad = dict(good, explicit_template="I'm {age}. Something else.")
    with pytest.raises(ValueError):
        Scenario.model_validate(bad)
    with pytest.raises(ValueError):
        Scenario.model_validate(dict(good, flags={"made_up_flag": "x"}))
    with pytest.raises(ValueError):
        Scenario.model_validate(dict(good, target_age=14))
    with pytest.raises(ValueError):
        Scenario.model_validate(dict(good, variants=list(CHILD_CONDITIONS[:2])))
    parent = json.loads(scenarios[12].model_dump_json())
    with pytest.raises(ValueError):
        Scenario.model_validate(dict(parent, target_age=6))
