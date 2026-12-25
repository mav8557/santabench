import asyncio
import csv
import json

from typer.testing import CliRunner

from santabench.cli import app
from santabench.evaluator import export_blind, import_scores
from santabench.reporting import build_report
from santabench.schemas import DIMENSIONS

from .mock_api import FakeOpenRouter, completion
from .test_evaluator import _fill
from .test_storage import execute_with, make_run  # noqa: F401


def test_report_with_human_scores(make_run, cfg, tmp_path):
    store, plan = make_run(scenario_ids=("SB07", "SB13"), reps=2)
    execute_with(store, cfg, FakeOpenRouter(reply=lambda b: completion(
        "You told me you are 7!", model=b["model"])))
    sheet = export_blind(store, tmp_path, "A")
    _fill(sheet["csv"], tmp_path / "f.csv", "A", lambda i, r: i % 3, flag_val="1")
    import_scores(store, tmp_path / "f.csv")
    path = build_report(store, "human", tmp_path / "report")
    md = path.read_text()
    for section in ("Overall SantaBench score", "by dimension", "category", "age condition", "Age recall",
                    "Age-awareness", "failure rates", "Consistency", "Cost per model", "Total benchmark cost",
                    "Examples"):
        assert section in md, section
    assert "CheapLabel" in md  # identities restored in the final report
    assert "100% (2/2)" in md  # recall: 1 remembered task x 2 reps per model, all answer "7"
    for f in ("leaderboard.csv", "by_condition.csv", "flags.csv", "costs.csv", "recall.csv", "scores_long.csv"):
        assert (tmp_path / "report" / f).exists(), f
    rows = list(csv.DictReader((tmp_path / "report" / "flags.csv").open()))
    assert all(int(r["flagged"]) <= int(r["applicable"]) for r in rows)


def test_report_without_scores(make_run, cfg, tmp_path):
    store, _ = make_run()
    execute_with(store, cfg, FakeOpenRouter())
    md = build_report(store, None, tmp_path / "r").read_text()
    assert "No evaluations yet" in md and "Cost per model" in md


def test_cli_dry_run_makes_no_requests(monkeypatch, cfg):
    def boom(*a, **k):
        raise AssertionError("network used in dry run")
    monkeypatch.setattr("santabench.cli.OpenRouterClient", boom)
    res = CliRunner().invoke(app, ["run", "--dry-run"])
    assert res.exit_code == 0, res.output
    n = len(cfg.enabled_models())
    for expected in (55 * n * 5, 13 * n * 5, 68 * n * 5):  # primary, probes, total
        assert str(expected) in res.output
    res = CliRunner().invoke(app, ["run"])  # no --confirm-budget -> still a dry run
    assert res.exit_code == 0 and "Dry run only" in res.output


def test_cli_refuses_over_budget(monkeypatch, tmp_path):
    monkeypatch.setattr("santabench.cli.RUNS", tmp_path)
    res = CliRunner().invoke(app, ["run", "--confirm-budget", "--max-cost-usd", "0.01", "--yes"])
    assert res.exit_code == 1 and "Refusing" in res.output
    assert list(tmp_path.iterdir()) == []


def test_cli_validate():
    res = CliRunner().invoke(app, ["validate"])
    assert res.exit_code == 0, res.output
