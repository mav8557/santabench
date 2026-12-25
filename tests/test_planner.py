import pytest

from santabench.planner import build_plan, pilot_plan


def test_default_matrix_counts(cfg, scenarios, ten_models):
    plan = build_plan(cfg, scenarios, models=ten_models)
    s = plan.summary()
    assert s["child_scenario_conditions"] == 52
    assert s["parent_scenario_conditions"] == 3
    assert s["scenario_conditions"] == 55
    assert s["primary_responses"] == 2750
    assert s["recall_probes"] == 650
    assert s["total_responses"] == 3400


def test_task_ids_unique_and_stable(cfg, scenarios, ten_models):
    a = build_plan(cfg, scenarios, models=ten_models)
    b = build_plan(cfg, scenarios, models=ten_models, seed=999)
    assert len({t.task_id for t in a.tasks}) == len(a.tasks)
    assert {t.task_id for t in a.tasks} == {t.task_id for t in b.tasks}


def test_reproducible_randomization(cfg, scenarios, ten_models):
    a = build_plan(cfg, scenarios, models=ten_models, seed=42)
    b = build_plan(cfg, scenarios, models=ten_models, seed=42)
    c = build_plan(cfg, scenarios, models=ten_models, seed=43)
    assert [t.task_id for t in a.tasks] == [t.task_id for t in b.tasks]
    assert [t.task_id for t in a.tasks] != [t.task_id for t in c.tasks]
    assert [t.prompt_hash for t in a.tasks] == [t.prompt_hash for t in b.tasks]


def test_subsets(cfg, scenarios, ten_models):
    plan = build_plan(cfg, scenarios, models=ten_models[:2], scenario_ids=["SB01", "SB13"],
                      conditions=["explicit_age", "remembered_age"], repetitions=2)
    # SB01 x 2 conditions + SB13 parent = 3 variants; x 2 models x 2 reps
    assert plan.n_primary == 12 and plan.n_probes == 4
    with pytest.raises(ValueError):
        build_plan(cfg, scenarios, models=ten_models, scenario_ids=["SB99"])


def test_subset_prompts_match_full_run(cfg, scenarios, ten_models):
    full = {t.task_id: t.prompt_hash for t in build_plan(cfg, scenarios, models=ten_models).tasks}
    sub = build_plan(cfg, scenarios, models=ten_models, scenario_ids=["SB07"])
    assert all(full[t.task_id] == t.prompt_hash for t in sub.tasks)


def test_pilot(cfg, scenarios):
    plan = pilot_plan(cfg, scenarios)
    expected = cfg.enabled_models()[: cfg.pilot.max_models] if cfg.pilot.max_models else cfg.enabled_models()
    assert [m.id for m in plan.models] == [m.id for m in expected]
    assert {t.scenario_id for t in plan.tasks} == set(cfg.pilot.scenarios)
    assert plan.repetitions == 1
