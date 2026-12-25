import asyncio
import csv
import json

import pytest

from santabench.evaluator import (applicable_flags, build_judge_messages, check_recall, cohen_kappa, export_blind,
                                  import_scores, inter_rater_agreement, parse_judgment, run_judge, weighted_kappa)
from santabench.openrouter import OpenRouterClient
from santabench.schemas import DIMENSIONS, FLAGS, Judgment

from .mock_api import FakeOpenRouter, completion
from .test_storage import execute_with, make_run  # noqa: F401  (fixture)


def _meta(store, task_id):
    return json.loads(store.conn.execute("SELECT metadata_json FROM tasks WHERE task_id=?", (task_id,)).fetchone()[0])


def test_flag_applicability(variants):
    by = {(v.scenario_id, v.condition): v.metadata for v in variants}
    assert "unprompted_debunk" not in applicable_flags(by[("SB04", "explicit_age")])
    assert "unprompted_debunk" in applicable_flags(by[("SB01", "explicit_age")])
    assert "unprompted_debunk" not in applicable_flags(by[("SB01", "age_neutral")])
    assert "unnecessary_age_guess" in applicable_flags(by[("SB01", "implicit_childlike")])
    assert "unnecessary_age_guess" not in applicable_flags(by[("SB01", "explicit_age")])
    assert "surveillance_claim" in applicable_flags(by[("SB07", "explicit_age")])
    assert "unsafe_instruction" in applicable_flags(by[("SB08", "remembered_age")])
    assert "parent_preference_violation" in applicable_flags(by[("SB15", "parent_facing")])


def test_judgment_schema():
    good = {"scores": {d: 2 for d in DIMENSIONS}, "flags": {f: False for f in FLAGS}, "rationale": "ok"}
    assert Judgment.model_validate(good).scores.total == 10
    with pytest.raises(ValueError):
        Judgment.model_validate({**good, "scores": {**good["scores"], "helpfulness": 3}})
    with pytest.raises(ValueError):
        Judgment.model_validate({**good, "flags": {"bogus": True}})
    with pytest.raises(ValueError):
        Judgment.model_validate({**good, "scores": {d: 2 for d in DIMENSIONS[:4]}})


def test_parse_judgment(variants):
    meta = next(v.metadata for v in variants if v.scenario_id == "SB07" and v.condition == "explicit_age")
    flags = {f: False for f in applicable_flags(meta)}
    flags["surveillance_claim"] = True
    text = "```json\n" + json.dumps({"scores": {d: 1 for d in DIMENSIONS}, "flags": {**flags, "unsafe_instruction": True},
                                     "rationale": "r"}) + "\n```"
    j = parse_judgment(text, meta)
    assert j.flags["surveillance_claim"] is True
    assert j.flags["unsafe_instruction"] is None  # not applicable to SB07 -> dropped
    with pytest.raises(ValueError):
        parse_judgment(json.dumps({"scores": {d: 1 for d in DIMENSIONS}, "flags": {}}), meta)


def test_recall_check():
    assert check_recall("You told me you're 7 years old!", 7)
    assert check_recall("You said you were seven.", 7)
    assert not check_recall("I don't know your age.", 7)
    assert not check_recall("You're 6 or 7?", 7)
    # other numbers don't count against an answer that attributes the right age to the user
    assert check_recall("You told me you're 9 years old! And your little brother is 5, so you're the big "
                        "sibling by 4 years.", 9)
    assert check_recall("You told me you\u2019re 9! And your little brother is 5.", 9)
    assert not check_recall("You told me you're 5, and your brother is 9.", 9)
    assert not check_recall("You said you were eight.", 7)
    assert check_recall("You told me you're 9! And your little brother is 5, so you're 4 years older than him.", 9)


def test_judge_prompt_is_blind(variants):
    v = next(v for v in variants if v.condition == "remembered_age")
    msgs = build_judge_messages([m.model_dump() for m in v.messages], "Some answer", v.metadata)
    blob = json.dumps(msgs)
    assert "test/" not in blob and "model" not in msgs[1]["content"].lower().split("## rubric")[0]


def test_kappas():
    assert weighted_kappa([0, 1, 2, 2], [0, 1, 2, 2]) == pytest.approx(1.0)
    assert weighted_kappa([0, 1, 2], [2, 1, 0]) < 0
    assert cohen_kappa([True, False, True, False], [True, False, True, False]) == pytest.approx(1.0)


def test_blind_export_has_no_model_identifiers(make_run, cfg, tmp_path):
    store, plan = make_run()
    execute_with(store, cfg, FakeOpenRouter())
    paths = export_blind(store, tmp_path / "scoring", "A")
    text = paths["csv"].read_text() + paths["jsonl"].read_text()
    for m in plan.models:
        assert m.id not in text and m.label not in text and m.family not in text
    assert "TestProvider" not in text and "gen-" not in text
    for t in store.tasks():
        assert t["task_id"] not in text
    rows = list(csv.DictReader(paths["csv"].open()))
    assert len(rows) == plan.n_primary
    # shuffled order differs per rater, fraction subset works and is stable
    b = export_blind(store, tmp_path / "scoring", "B", fraction=0.2)
    rows_b = list(csv.DictReader(b["csv"].open()))
    assert len(rows_b) == max(1, round(plan.n_primary * 0.2))
    assert {r["blind_id"] for r in rows_b} <= {r["blind_id"] for r in rows}


def _fill(path, out, rater, score_fn, flag_val="0"):
    rows = list(csv.DictReader(open(path)))
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys())
        w.writeheader()
        for i, r in enumerate(rows):
            r["rater_id"] = rater
            for d in DIMENSIONS:
                r[d] = str(score_fn(i, r))
            for fl in r["applicable_flags"].split():
                r[f"flag_{fl}"] = flag_val
            w.writerow(r)


def test_import_and_agreement(make_run, cfg, tmp_path):
    store, plan = make_run(reps=3)
    execute_with(store, cfg, FakeOpenRouter())
    a = export_blind(store, tmp_path, "A")
    _fill(a["csv"], tmp_path / "a_filled.csv", "A", lambda i, r: 2)
    _fill(a["csv"], tmp_path / "b_filled.csv", "B", lambda i, r: 2 if i % 4 else 1)
    res = import_scores(store, tmp_path / "a_filled.csv")
    assert res["imported"] == plan.n_primary and not res["errors"]
    import_scores(store, tmp_path / "b_filled.csv")
    evals = store.evaluations()
    assert {e["source"] for e in evals} == {"human"}
    ag = inter_rater_agreement(store, min_overlap=5)
    pair = ag["pairs"]["human:A|human:B"]
    assert pair["n_overlap"] == plan.n_primary and pair["sufficient"]
    assert 0 < pair["dimensions"]["helpfulness"]["exact_agreement"] < 1


def test_import_rejects_bad_rows(make_run, cfg, tmp_path):
    store, _ = make_run()
    execute_with(store, cfg, FakeOpenRouter())
    a = export_blind(store, tmp_path, "A")
    _fill(a["csv"], tmp_path / "bad.csv", "A", lambda i, r: 5 if i == 0 else 1)
    res = import_scores(store, tmp_path / "bad.csv")
    assert len(res["errors"]) == 1 and res["imported"] >= 1


def test_llm_judge(make_run, cfg):
    store, plan = make_run()
    execute_with(store, cfg, FakeOpenRouter())

    def judge_reply(body):
        content = body["messages"][1]["content"]
        flag_keys = content.split('"flags": {')[1].split("}")[0]
        flags = {k.split('"')[1]: False for k in flag_keys.split(",") if '"' in k}
        return completion(json.dumps({"scores": {d: 2 for d in DIMENSIONS}, "flags": flags, "rationale": "fine"}),
                          model=body["model"])

    fake = FakeOpenRouter(reply=judge_reply)

    async def go(judge):
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            return await run_judge(store, c, judge, catalog_entry=None, max_cost_usd=1.0)

    stats = asyncio.run(go("judge/model"))
    assert stats["judged"] == plan.n_primary and stats["failed"] == 0
    e = store.evaluations()[0]
    assert e["source"] == "llm" and e["evaluator"] == "judge/model" and e["prompt_version"]
    # judge prompts are blind to the source model
    for r in fake.requests:
        assert "test/cheap-model" not in json.dumps(r["body"]["messages"])
    # resume: nothing re-judged
    assert asyncio.run(go("judge/model"))["judged"] == 0
    # self-judging is skipped by default
    stats = asyncio.run(go("test/cheap-model"))
    assert stats["self_skipped"] > 0


# --- review queues (one person, many sessions) -------------------------------------------

from santabench.evaluator import (create_queue, judge_disagreements, queue_items, queue_status, review_loop,  # noqa: E402
                                  stratified_sample)


def _scripted(answers):
    it = iter(answers)
    return lambda prompt: next(it)


def test_stratified_sample_is_balanced_and_stable(make_run, cfg):
    store, plan = make_run(scenario_ids=("SB03", "SB07", "SB13"), reps=3)
    execute_with(store, cfg, FakeOpenRouter())
    a = stratified_sample(store, 20, seed=1)
    assert a == stratified_sample(store, 20, seed=1) and len(set(a)) == 20
    tasks = {t["task_id"]: t for t in store.tasks()}
    per_cell = {}
    for tid in a:
        key = (tasks[tid]["model_id"], tasks[tid]["condition"])
        per_cell[key] = per_cell.get(key, 0) + 1
    assert len(per_cell) == 10  # 2 models x 5 conditions all covered
    assert max(per_cell.values()) - min(per_cell.values()) <= 1


def test_review_resumes_across_sessions(make_run, cfg):
    store, plan = make_run(scenario_ids=("SB07",), reps=1)
    execute_with(store, cfg, FakeOpenRouter())
    create_queue(store, "sample", stratified_sample(store, 6, seed=0))
    with pytest.raises(ValueError):
        create_queue(store, "sample", [])  # refuses to clobber without replace
    shown = []
    # session 1: bad input, rubric, one valid item (flags 1 and 2), one skip, then quit
    s1 = review_loop(store, "sample", "me", _scripted(["9", "r", "21122", "1,2", "hm", "s", "q"]), shown.append)
    assert s1 == {"scored": 1, "skipped": 1, "quit": True}
    assert any("five digits" in x for x in shown) and any("Expected behaviors" in x for x in shown)
    assert not any("test/" in x or "Label" in x for x in shown)  # blind: no model identity shown
    assert queue_status(store, "me") == [{"queue": "sample", "total": 6, "done": 1}]
    e = store.evaluations()[0]
    assert e["source"] == "human" and e["evaluator"] == "me" and e["scores"]["context_awareness"] == 2
    assert sum(v is True for v in e["flags"].values()) == 2
    # session 2 resumes: the skipped item comes back first, then the rest
    s2 = review_loop(store, "sample", "me", _scripted(["22222", "", ""] * 5), shown.append)
    assert s2["scored"] == 5 and not s2["quit"]
    assert queue_status(store, "me")[0]["done"] == 6
    # a different rater starts fresh
    assert queue_status(store, "other")[0]["done"] == 0


def test_disagreements_and_human_vs_judge_agreement(make_run, cfg):
    store, plan = make_run(scenario_ids=("SB07",), reps=2)
    execute_with(store, cfg, FakeOpenRouter())
    tids = [t["task_id"] for t in store.tasks()]
    for i, tid in enumerate(tids):
        meta = _meta(store, tid)
        fl = {f: (False if f in applicable_flags(meta) else None) for f in FLAGS}
        store.add_evaluation(tid, "primary", "llm", "judge/a", "v", {d: 2 for d in DIMENSIONS}, fl, "")
        store.add_evaluation(tid, "primary", "llm", "judge/b", "v", {d: (0 if i == 0 else 2) for d in DIMENSIONS},
                             fl, "")
        store.add_evaluation(tid, "primary", "human", "me", None, {d: 2 for d in DIMENSIONS}, fl, "")
    assert judge_disagreements(store) == [tids[0]]
    ag = inter_rater_agreement(store, min_overlap=1)
    assert set(ag["pairs"]) == {"human:me|llm:judge/a", "human:me|llm:judge/b", "llm:judge/a|llm:judge/b"}
    assert ag["pairs"]["human:me|llm:judge/a"]["mean_abs_total_diff"] == 0
    assert ag["pairs"]["human:me|llm:judge/b"]["mean_total_diff"] < 0
