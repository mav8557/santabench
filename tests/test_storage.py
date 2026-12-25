import asyncio
import csv
import json
import sqlite3

import pytest

from santabench.accounting import estimate_cost
from santabench.openrouter import OpenRouterClient
from santabench.planner import build_plan
from santabench.runner import create_run, execute, progress_counts
from santabench.storage import RunStore

from .mock_api import FakeOpenRouter


@pytest.fixture
def make_run(tmp_path, cfg, scenarios, catalog, test_models):
    def _make(scenario_ids=("SB03", "SB13"), models=None, reps=1, run_id="r1"):
        plan = build_plan(cfg, scenarios, models=models or test_models, scenario_ids=list(scenario_ids),
                          repetitions=reps)
        store = RunStore.create(tmp_path, run_id)
        create_run(store, run_id, "test", cfg, plan, catalog, "2026-12-24", estimate_cost(cfg, plan, catalog), 5.0)
        return store, plan
    return _make


def execute_with(store, cfg, fake, max_cost=5.0):
    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            return await execute(store, c, cfg, max_cost)
    return asyncio.run(go())


def test_run_never_overwritten(make_run, tmp_path):
    make_run()
    with pytest.raises(FileExistsError):
        RunStore.create(tmp_path, "r1")


def test_manifest_contents(make_run):
    store, plan = make_run()
    m = json.loads((store.run_dir / "manifest.json").read_text())
    assert m["dataset"]["sha256"] and m["plan"]["primary_responses"] == plan.n_primary
    assert m["config"]["experiment"]["seed"] == plan.seed
    assert set(m["model_catalog_snapshot"]["entries"]) == {"test/cheap-model", "test/reasoner"}
    assert "python" in m["environment"] and "httpx" in m["environment"]["dependencies"]
    assert "OPENROUTER" not in json.dumps(m) and "sk-" not in json.dumps(m)


def test_full_run_and_probe_ordering(make_run, cfg):
    store, plan = make_run()
    fake = FakeOpenRouter()
    res = execute_with(store, cfg, fake)
    assert res.completed == plan.n_responses and res.failed == 0
    # every remembered-age probe request carries the full history + the primary answer, after it
    primary_by_task = {}
    for i, r in enumerate(fake.requests):
        msgs = r["body"]["messages"]
        if msgs[-1]["content"] == cfg.recall_probe:
            history = msgs[:-2]
            assert [m["role"] for m in history] == ["system", "user", "assistant", "user", "assistant", "user"]
            assert msgs[-2]["role"] == "assistant"
            # the primary request with identical history came earlier and its answer is what was replayed
            earlier = [j for j, q in enumerate(fake.requests[:i]) if q["body"]["messages"] == history
                       and q["body"]["model"] == r["body"]["model"]]
            assert earlier, "probe issued before its primary"
            primary_by_task[i] = earlier[0]
        else:
            assert cfg.recall_probe not in json.dumps(msgs)
    assert len(primary_by_task) == plan.n_probes
    rows = store.rows("SELECT kind, count(*) n FROM responses GROUP BY kind")
    assert {r["kind"]: r["n"] for r in rows} == {"primary": plan.n_primary, "recall_probe": plan.n_probes}


def test_responses_immutable(make_run, cfg):
    store, _ = make_run()
    execute_with(store, cfg, FakeOpenRouter())
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("UPDATE responses SET content='x'")
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("DELETE FROM tasks")


def test_resume_does_not_repeat_completed(make_run, cfg, tmp_path):
    store, plan = make_run()
    # first pass: the reasoner fails with a non-retryable error -> its tasks stay incomplete
    first = FakeOpenRouter(fail_models={"test/reasoner"})
    r1 = execute_with(store, cfg, first)
    assert r1.failed > 0
    counts = progress_counts(store)
    assert counts["primary_done"] < counts["primary_total"]
    store.close()

    # "interrupted": reopen from disk and resume
    store2 = RunStore.open(tmp_path, "r1")
    second = FakeOpenRouter()
    r2 = execute_with(store2, cfg, second)
    assert r2.failed == 0
    assert all(q["body"]["model"] == "test/reasoner" for q in second.requests)
    c = progress_counts(store2)
    assert c["primary_done"] == c["primary_total"] and c["probe_done"] == c["probe_total"]
    # a third resume does nothing
    third = FakeOpenRouter()
    execute_with(store2, cfg, third)
    assert third.requests == []
    # failed attempts were recorded
    assert any(e["outcome"] == "error" for e in store2.errors())


def test_budget_stops_run(make_run, cfg):
    store, plan = make_run(reps=3)
    fake = FakeOpenRouter()  # each response costs 0.0001
    res = execute_with(store, cfg, fake, max_cost=0.00025)
    assert res.stopped_reason and "budget" in res.stopped_reason
    assert len(fake.requests) < plan.n_responses
    assert len(fake.requests) <= 3 + cfg.experiment.concurrency


def test_fatal_status_stops_run(make_run, cfg):
    store, plan = make_run(reps=3)
    fake = FakeOpenRouter(script={i: (402, {"error": {"code": 402, "message": "no credits"}}, None) for i in range(99)})
    res = execute_with(store, cfg, fake)
    assert "402" in res.stopped_reason
    assert len(fake.requests) <= cfg.experiment.concurrency


def test_exports(make_run, cfg):
    store, plan = make_run()
    execute_with(store, cfg, FakeOpenRouter())
    paths = store.export()
    lines = paths["responses.jsonl"].read_text().splitlines()
    assert len(lines) == plan.n_responses
    rec = json.loads(lines[0])
    assert rec["cost_usd"] == 0.0001 and rec["prompt_tokens"] == 50 and rec["messages"]
    with paths["responses.csv"].open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == plan.n_responses and rows[0]["model_id"]
    assert paths["errors.jsonl"].exists()
