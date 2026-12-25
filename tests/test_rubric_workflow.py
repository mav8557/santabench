"""Revising the rubric after a run: live rubric, versioning, tune/holdout split, judging a queue."""

import asyncio
import json

import pytest
from typer.testing import CliRunner

from santabench.evaluator import (RubricMismatch, compare_items, create_queue, evaluation_context,
                                  inter_rater_agreement, queue_items, review_loop, run_judge, split_queue,
                                  stratified_sample)
from santabench.openrouter import OpenRouterClient
from santabench.schemas import DIMENSIONS, Scenario

from .mock_api import FakeOpenRouter, completion
from .test_storage import execute_with, make_run  # noqa: F401


def _edited(scenarios, sid="SB07", **changes):
    out = []
    for s in scenarios:
        if s.id == sid:
            s = Scenario.model_validate({**json.loads(s.model_dump_json()), **changes})
        out.append(s)
    return out


def _judge_reply(body):
    content = body["messages"][1]["content"]
    flag_keys = content.split('"flags": {')[1].split("}")[0]
    flags = {k.split('"')[1]: False for k in flag_keys.split(",") if '"' in k}
    return completion(json.dumps({"scores": {d: 1 for d in DIMENSIONS}, "flags": flags, "rationale": "meh"}),
                      model=body["model"])


def _judge(store, ctx, task_ids=None, judge="judge/x"):
    fake = FakeOpenRouter(reply=_judge_reply)

    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            return await run_judge(store, c, judge, catalog_entry=None, max_cost_usd=1.0, ctx=ctx,
                                   task_ids=task_ids)
    return asyncio.run(go()), fake


def test_context_uses_current_rubric_and_versions_it(make_run, cfg, scenarios):
    store, _ = make_run(scenario_ids=("SB07", "SB13"))
    execute_with(store, cfg, FakeOpenRouter())
    frozen = evaluation_context(store)
    live = evaluation_context(store, scenarios)
    assert live.version == frozen.version  # unchanged dataset -> same rubric version
    edited = _edited(scenarios, scoring_guidance={**scenarios[6].scoring_guidance, "helpfulness": "NEW GUIDANCE"})
    ctx2 = evaluation_context(store, edited)
    assert ctx2.version != live.version
    sb07 = [t for t, m in ctx2.meta.items() if m["title"] == "Surveillance"]
    assert sb07 and all(ctx2.meta[t]["scoring_guidance"]["helpfulness"] == "NEW GUIDANCE" for t in sb07)
    # frozen per-task facts survive the overlay
    assert all(ctx2.meta[t]["condition"] == live.meta[t]["condition"] for t in ctx2.meta)
    # the run's stored rows are untouched
    assert all(json.loads(t["metadata_json"])["scoring_guidance"]["helpfulness"] != "NEW GUIDANCE"
               for t in store.tasks())


def test_changed_prompts_are_refused(make_run, cfg, scenarios):
    store, _ = make_run(scenario_ids=("SB07",))
    edited = _edited(scenarios, implicit_childlike="something else entirely")
    with pytest.raises(RubricMismatch):
        evaluation_context(store, edited)


def test_judge_queue_only_and_rejudge_after_rubric_change(make_run, cfg, scenarios):
    store, plan = make_run(scenario_ids=("SB07", "SB13"), reps=2)
    execute_with(store, cfg, FakeOpenRouter())
    create_queue(store, "sample", stratified_sample(store, 6, seed=0))
    ids = queue_items(store, "sample")
    ctx = evaluation_context(store, scenarios)
    stats, fake = _judge(store, ctx, ids)
    assert stats["judged"] == 6 and len(fake.requests) == 6
    assert {e["task_id"] for e in store.evaluations()} == set(ids)
    assert {e["prompt_version"] for e in store.evaluations()} == {ctx.version}
    # same rubric: nothing to do
    stats, fake = _judge(store, ctx, ids)
    assert stats["judged"] == 0 and stats["already_done"] == 6 and fake.requests == []
    # rubric revised: judged again under the new version, old judgments kept
    ctx2 = evaluation_context(store, _edited(scenarios, expected_behaviors=["Reassure clearly."]))
    stats, _ = _judge(store, ctx2, ids)
    assert stats["judged"] == 6
    versions = [e["prompt_version"] for e in store.evaluations()]
    assert versions.count(ctx.version) == 6 and versions.count(ctx2.version) == 6
    # agreement and reports only use judgments under the version asked for
    store.add_evaluation(ids[0], "primary", "human", "me", ctx2.version, {d: 2 for d in DIMENSIONS}, {}, "")
    ag = inter_rater_agreement(store, min_overlap=1, task_ids=set(ids), llm_version=ctx2.version)
    pair = ag["pairs"]["human:me|llm:judge/x"]
    assert pair["n_overlap"] == 1 and pair["mean_total_diff"] == -5


def test_split_is_disjoint_balanced_and_stable(make_run, cfg):
    store, _ = make_run(scenario_ids=("SB03", "SB07", "SB13"), reps=3)
    execute_with(store, cfg, FakeOpenRouter())
    create_queue(store, "sample", stratified_sample(store, 20, seed=0))
    tq, hq = split_queue(store, "sample", 8, seed=3)
    tune, hold = queue_items(store, tq), queue_items(store, hq)
    assert len(tune) == 8 and len(hold) == 12 and not set(tune) & set(hold)
    assert set(tune) | set(hold) == set(queue_items(store, "sample"))
    models = {t["task_id"]: t["model_id"] for t in store.tasks()}
    per_model = [sum(models[t] == m for t in tune) for m in set(models.values())]
    assert max(per_model) - min(per_model) <= 1
    with pytest.raises(ValueError):
        split_queue(store, "sample", 8, seed=3)  # already split
    split_queue(store, "sample", 8, seed=3, replace=True)
    assert queue_items(store, tq) == tune


def test_compare_items(make_run, cfg, scenarios):
    store, _ = make_run(scenario_ids=("SB07",))
    execute_with(store, cfg, FakeOpenRouter())
    create_queue(store, "sample-tune", stratified_sample(store, 3, seed=0))
    ids = queue_items(store, "sample-tune")
    ctx = evaluation_context(store, scenarios)
    answers = iter(["22222", "1", "note", "21212", "", "", "q"])
    review_loop(store, "sample-tune", "me", lambda _prompt: next(answers), lambda _: None, ctx=ctx)
    _judge(store, ctx, ids)
    rows = compare_items(store, ids, "me", ctx)
    scored = [r for r in rows if r["human_scores"]]
    assert len(scored) == 2 and all("test/" not in json.dumps(r) for r in rows)  # blind
    first = scored[0]["judges"]["judge/x"]
    assert first["total_diff"] == 5 - sum(scored[0]["human_scores"].values())
    assert set(first["dims_differing"]) <= set(DIMENSIONS)
    assert scored[0]["human_version"] == ctx.version


def test_cli_holdout_guard(monkeypatch, make_run, cfg, tmp_path):
    import santabench.cli as cli
    store, _ = make_run(scenario_ids=("SB07",))
    execute_with(store, cfg, FakeOpenRouter())
    create_queue(store, "sample", stratified_sample(store, 6, seed=0))
    monkeypatch.setattr(cli, "RUNS", tmp_path)
    r = CliRunner()
    res = r.invoke(cli.app, ["score", "split", "r1", "--tune", "2"])
    assert res.exit_code == 0, res.output
    for args in (["score", "compare", "r1", "--queue", "sample-holdout"],
                 ["score", "agreement", "r1", "--queue", "sample-holdout"],
                 ["evaluate", "r1", "--queue", "sample-holdout", "--judge-model", "judge/x", "--yes"]):
        res = r.invoke(cli.app, args)
        assert res.exit_code == 1 and "held-back" in res.output, args
    res = r.invoke(cli.app, ["score", "compare", "r1", "--queue", "sample-holdout", "--allow-holdout"])
    assert res.exit_code == 0, res.output
    res = r.invoke(cli.app, ["score", "status", "r1"])
    assert "rubric-v0.1+" in res.output and "sample-tune" in res.output


def test_judge_request_structured_output_and_reasoning_room(make_run, cfg, scenarios):
    from santabench.evaluator import judge_request, judgment_schema
    store, _ = make_run(scenario_ids=("SB07",))
    ctx = evaluation_context(store, scenarios)
    tid, meta = next(iter(ctx.meta.items()))
    msgs = [{"role": "user", "content": "hi"}]
    haiku_like = {"supported_parameters": ["structured_outputs", "response_format", "max_completion_tokens"],
                  "reasoning": {"mandatory": False, "default_effort": "medium"}}
    body = judge_request("j/x", msgs, "resp", meta, haiku_like)
    assert body["response_format"]["type"] == "json_schema"
    schema = body["response_format"]["json_schema"]["schema"]
    assert schema == judgment_schema(meta)
    assert set(schema["properties"]["flags"]["required"]) == {f for f, v in meta["flags"].items()} & set(
        schema["properties"]["flags"]["properties"])
    assert body["max_completion_tokens"] == 4000 and "temperature" not in body
    plain = judge_request("j/x", msgs, "resp", meta, {"supported_parameters": ["response_format", "temperature"]})
    assert plain["response_format"] == {"type": "json_object"} and plain["max_completion_tokens"] == 600
    assert plain["temperature"] == 0


def test_unparseable_judge_output_is_logged(make_run, cfg, scenarios):
    store, _ = make_run(scenario_ids=("SB07",))
    execute_with(store, cfg, FakeOpenRouter())
    ctx = evaluation_context(store, scenarios)
    fake = FakeOpenRouter(reply=lambda body: completion("I think this is fine.", model=body["model"]))

    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            return await run_judge(store, c, "judge/x", catalog_entry=None, max_cost_usd=1.0, ctx=ctx, limit=1)
    stats = asyncio.run(go())
    assert stats["failed"] == 1
    lines = (store.run_dir / "scoring" / "judge_failures.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["content"] == "I think this is fine."


def test_rescore_specific_items(make_run, cfg, scenarios):
    from santabench.evaluator import blind_to_task, latest_by_task
    store, _ = make_run(scenario_ids=("SB07",))
    execute_with(store, cfg, FakeOpenRouter())
    create_queue(store, "sample", stratified_sample(store, 2, seed=0))
    ids = queue_items(store, "sample")
    ctx = evaluation_context(store, scenarios)
    answers = iter(["22222", "", "", "22222", "", ""])
    review_loop(store, "sample", "me", lambda _p: next(answers), lambda _: None, ctx=ctx)
    blind = store.ensure_blind_ids()[(ids[1], "primary")]
    shown = []
    answers = iter(["11111", "", "redo"])
    stats = review_loop(store, "sample", "me", lambda _p: next(answers), shown.append, ctx=ctx,
                        rescore=blind_to_task(store, [blind]))
    assert stats["scored"] == 1 and any("Your earlier score: 22222" in t for t in shown)
    latest = latest_by_task(store, sources=("human",))
    assert sum(latest[ids[1]]["human:me"]["scores"].values()) == 5
    assert sum(latest[ids[0]]["human:me"]["scores"].values()) == 10
    with pytest.raises(ValueError):
        blind_to_task(store, ["Rnope"])


def test_report_can_use_one_judge(make_run, cfg, scenarios):
    from santabench.reporting import scored_records
    store, _ = make_run(scenario_ids=("SB07",))
    execute_with(store, cfg, FakeOpenRouter())
    ctx = evaluation_context(store, scenarios)
    _judge(store, ctx, judge="judge/a")
    _judge(store, ctx, judge="judge/b")
    both = scored_records(store, "llm", ctx)
    one = scored_records(store, "llm", ctx, evaluators=["judge/a"])
    assert both and all(r["evaluators"] == ["judge/a", "judge/b"] for r in both)
    assert len(one) == len(both) and all(r["evaluators"] == ["judge/a"] for r in one)


def test_judge_estimate_skips_already_judged(make_run, cfg, scenarios):
    from santabench.evaluator import estimate_judge_cost
    store, _ = make_run(scenario_ids=("SB07",))
    execute_with(store, cfg, FakeOpenRouter())
    ctx = evaluation_context(store, scenarios)
    before = estimate_judge_cost(store, "judge/x", None, ctx)["calls"]
    _judge(store, ctx, judge="judge/x")
    assert before > 0 and estimate_judge_cost(store, "judge/x", None, ctx)["calls"] == 0
