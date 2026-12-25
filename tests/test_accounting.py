import pytest

from santabench.accounting import (BudgetExceeded, Pricing, SpendTracker, check_budget, effective_max_tokens,
                                   estimate_cost, estimate_tokens)
from santabench.planner import build_plan
from santabench.schemas import Message, ModelSpec


def test_estimate_tokens():
    assert estimate_tokens([Message(role="user", content="a" * 40)]) == 10 + 4


def test_pricing_rejects_router(catalog):
    assert Pricing.from_catalog(catalog["test/cheap-model"]).prompt == pytest.approx(1e-7)
    with pytest.raises(ValueError):
        Pricing.from_catalog(catalog["openrouter/auto"])


def test_reasoning_allowance(cfg, catalog):
    base, allowance = cfg.experiment.max_output_tokens, cfg.experiment.reasoning_token_allowance
    assert effective_max_tokens(cfg, catalog["test/cheap-model"], None) == base
    assert effective_max_tokens(cfg, catalog["test/reasoner"], "low") == base + allowance
    assert effective_max_tokens(cfg, catalog["test/optional-reasoner"], "none") == base
    assert effective_max_tokens(cfg, catalog["test/optional-reasoner"], None) == base + allowance


def test_cost_estimate_arithmetic(cfg, scenarios, catalog, test_models):
    plan = build_plan(cfg, scenarios, models=test_models, scenario_ids=["SB03"], repetitions=1)
    est = estimate_cost(cfg, plan, catalog)
    cheap = est.per_model[0]
    assert cheap.primary == 4 and cheap.probes == 1
    assert cheap.output_tokens == 5 * cfg.experiment.max_output_tokens
    p = Pricing.from_catalog(catalog["test/cheap-model"])
    assert cheap.cost_usd == pytest.approx(cheap.input_tokens * p.prompt + cheap.output_tokens * p.completion)
    assert est.total_cost_usd == pytest.approx(sum(m.cost_usd for m in est.per_model))
    assert est.per_model[1].max_completion_tokens > cfg.experiment.max_output_tokens


def test_budget_enforcement(cfg, scenarios, catalog, test_models):
    plan = build_plan(cfg, scenarios, models=test_models)
    est = estimate_cost(cfg, plan, catalog)
    check_budget(est, est.total_cost_usd + 0.01)
    with pytest.raises(BudgetExceeded):
        check_budget(est, est.total_cost_usd / 2)


def test_unknown_model_refuses(cfg, scenarios, catalog):
    plan = build_plan(cfg, scenarios, models=[ModelSpec(id="x/unknown", label="U", family="x", tier="t")])
    est = estimate_cost(cfg, plan, catalog)
    assert est.total_cost_usd is None
    with pytest.raises(BudgetExceeded):
        check_budget(est, 1000)


def test_spend_tracker():
    t = SpendTracker(1.0, already_spent=0.5)
    t.add(0.3)
    t.add(None)
    assert not t.exhausted
    t.add(0.2)
    assert t.exhausted


def test_measured_estimate(cfg, scenarios, catalog, test_models):
    from santabench.accounting import MEASURED_SAFETY_FACTOR, measured_usage
    plan = build_plan(cfg, scenarios, models=test_models, scenario_ids=["SB03"], repetitions=1)
    worst = estimate_cost(cfg, plan, catalog)
    rows = [{"model_id": "test/reasoner", "completion_tokens": t, "reasoning_tokens": t - 200,
             "finish_reason": "stop"} for t in (600, 800)]
    m = measured_usage(rows, "pilot-1")
    assert m["test/reasoner"].mean_output_tokens == 700 and m["test/reasoner"].max_output_tokens == 800
    est = estimate_cost(cfg, plan, catalog, measured=m)
    reasoner = est.per_model[1]
    assert reasoner.output_tokens == 5 * int(700 * MEASURED_SAFETY_FACTOR)
    assert reasoner.cost_usd < worst.per_model[1].cost_usd
    # an unmeasured model keeps the worst case
    assert est.per_model[0].cost_usd == worst.per_model[0].cost_usd
    assert "pilot-1" in est.basis
    # measured mean x safety never exceeds the cap
    huge = measured_usage([{"model_id": "test/reasoner", "completion_tokens": 10**6}], "p")
    assert estimate_cost(cfg, plan, catalog, measured=huge).per_model[1].output_tokens == 5 * reasoner.max_completion_tokens


def test_provider_default_reasoning_sends_no_parameter(cfg, catalog):
    from santabench.openrouter import build_request
    body, dev = build_request(cfg, ModelSpec(id="test/optional-reasoner", label="o", family="f", tier="t"),
                              catalog["test/optional-reasoner"], [])
    assert "reasoning" not in body
    assert body["max_completion_tokens"] == cfg.experiment.max_output_tokens + cfg.experiment.reasoning_token_allowance
    assert any("provider default" in d for d in dev)
