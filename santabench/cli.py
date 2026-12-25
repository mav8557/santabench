"""SantaBench command-line interface."""

from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from . import accounting, evaluator, reporting
from .config import PROJECT_ROOT, Config, get_api_key, load_config
from .openrouter import ConfigurationError, OpenRouterClient, build_request
from .planner import Plan, build_plan, pilot_plan
from .runner import create_run, execute, progress_counts
from .scenarios import file_hash, load_scenarios
from .storage import RunStore, load_catalog, new_run_id, save_catalog

app = typer.Typer(help="SantaBench: how do language models handle Santa conversations with kids and parents?",
                  no_args_is_help=True, add_completion=False)
models_app = typer.Typer(help="Model registry and OpenRouter catalog.", no_args_is_help=True)
score_app = typer.Typer(help="Blinded human scoring workflow.", no_args_is_help=True)
app.add_typer(models_app, name="models")
app.add_typer(score_app, name="score")
console = Console()

RUNS = PROJECT_ROOT / "runs"
REPORTS = PROJECT_ROOT / "reports"

ConfigOpt = typer.Option(None, "--config", help="Experiment config YAML (default: config/default.yaml)")
ModelsOpt = typer.Option(None, "--models-file", help="Model registry YAML (default: config/models.yaml)")


def _load(config: Path | None, models_file: Path | None) -> tuple[Config, list]:
    cfg = load_config(config, models_file)
    return cfg, load_scenarios(cfg.dataset_path())


def _client(cfg: Config, need_key: bool = True) -> OpenRouterClient:
    key = get_api_key()
    if need_key and not key:
        console.print("[red]OPENROUTER_API_KEY is not set (environment or .env).[/red]")
        raise typer.Exit(2)
    return OpenRouterClient(key, cfg.openrouter.base_url, cfg.experiment.timeout_seconds, cfg.openrouter.app_title)


def _select_plan(cfg: Config, scenarios, pilot: bool, model: list[str] | None, scenario: list[str] | None,
                 condition: list[str] | None, repetitions: int | None, seed: int | None) -> Plan:
    if pilot:
        return pilot_plan(cfg, scenarios, seed=seed)
    models = cfg.enabled_models()
    if model:
        known = {m.id: m for m in cfg.models}
        missing = [m for m in model if m not in known]
        if missing:
            raise typer.BadParameter(f"not in models.yaml: {missing}")
        models = [known[m] for m in model]
    return build_plan(cfg, scenarios, models=models, scenario_ids=scenario, conditions=condition,
                      repetitions=repetitions, seed=seed)


MeasuredOpt = typer.Option(None, "--measured-from",
                           help="Base the estimate on token usage measured in an earlier run (e.g. the pilot)")


def _measured(run_id: str | None) -> dict | None:
    if not run_id:
        return None
    store = RunStore.open(RUNS, run_id)
    rows = store.rows("SELECT t.model_id, r.completion_tokens, r.reasoning_tokens, r.finish_reason "
                      "FROM responses r JOIN tasks t USING (task_id)")
    m = accounting.measured_usage(rows, run_id)
    if not m:
        console.print(f"[red]{run_id} has no responses with token usage[/red]")
        raise typer.Exit(1)
    t = Table(title=f"Measured output tokens per response in {run_id}")
    for col in ("Model", "n", "Mean out", "Max out", "Mean reasoning", "Hit token cap"):
        t.add_column(col)
    for mid, u in m.items():
        t.add_row(mid, str(u.n), f"{u.mean_output_tokens:.0f}", str(u.max_output_tokens),
                  f"{u.mean_reasoning_tokens:.0f}", f"[red]{u.hit_cap}[/red]" if u.hit_cap else "0")
    console.print(t)
    return m


def _print_plan(plan: Plan) -> None:
    s = plan.summary()
    t = Table(title="Experiment plan", show_header=False)
    for k, v in s.items():
        t.add_row(k.replace("_", " "), str(v))
    console.print(t)
    m = Table(title="Scenario × condition matrix (primary responses per cell = models × repetitions)")
    m.add_column("Scenario")
    conds = ["explicit_age", "remembered_age", "implicit_childlike", "age_neutral", "parent_facing"]
    for c in conds:
        m.add_column(c)
    cells = {(v.scenario_id, v.condition) for v in plan.variants}
    per = len(plan.models) * plan.repetitions
    for sid in sorted({v.scenario_id for v in plan.variants}):
        m.add_row(sid, *(str(per) if (sid, c) in cells else "·" for c in conds))
    console.print(m)


def _print_estimate(est: accounting.CostEstimate, cfg: Config, plan: Plan) -> None:
    labels = {m.id: m.label for m in cfg.models}
    t = Table(title=f"APPROXIMATE cost estimate — basis: {est.basis}; pricing snapshot "
                    f"{est.pricing_snapshot_at or 'MISSING'}")
    for col in ("Model", "Primary", "Probes", "Input tok", "Output tok (cap)", "Cap/resp", "Upper bound",
                "Rough expected", "Notes"):
        t.add_column(col)
    for m in est.per_model:
        t.add_row(labels.get(m.model_id, m.model_id), str(m.primary), str(m.probes), f"{m.input_tokens:,}",
                  f"{m.output_tokens:,}", str(m.max_completion_tokens),
                  "?" if m.cost_usd is None else f"${m.cost_usd:.2f}",
                  "?" if m.expected_cost_usd is None else f"${m.expected_cost_usd:.2f}", "; ".join(m.notes))
    console.print(t)
    total = est.total_cost_usd
    console.print(f"Models: {len(plan.models)} · repetitions: {plan.repetitions} · primary responses: "
                  f"{plan.n_primary} · recall probes: {plan.n_probes} · total responses: {plan.n_responses}")
    console.print(f"Estimated input tokens: {est.input_tokens:,} · estimated output tokens (at cap): "
                  f"{est.output_tokens:,}")
    console.print(f"[bold]Estimated total (budget-check figure): {'unknown' if total is None else f'${total:.2f}'}"
                  f"[/bold] — {est.basis}.")
    concurrency = cfg.experiment.concurrency
    dur = accounting.estimate_duration_s(plan, load_catalog()[0], concurrency)
    console.print(f"Rough duration at concurrency {concurrency}: ~{accounting.fmt_duration(dur)} (assumes "
                  f"~{accounting.ASSUMED_LATENCY_S['plain']:.0f}s per response, "
                  f"~{accounting.ASSUMED_LATENCY_S['reasoning']:.0f}s for reasoning models; the pilot measures it)")
    exp = est.expected_cost_usd
    console.print(f"Rough expected: {'unknown' if exp is None else f'${exp:.2f}'} — informational only; measured "
                  f"mean usage where available, otherwise answers at {accounting.EXPECTED_VISIBLE_FRACTION:.0%} of "
                  f"the answer cap and reasoning at {accounting.EXPECTED_REASONING_FRACTION:.0%} of the allowance.")


# ---------------------------------------------------------------------------
@app.command()
def validate(config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt) -> None:
    """Validate the dataset, configs, rendered prompts, and model request parameters."""
    cfg, scenarios = _load(config, models_file)
    plan = build_plan(cfg, scenarios, repetitions=1)
    catalog, fetched = load_catalog()
    problems = []
    for m in cfg.enabled_models():
        entry = catalog.get(m.id)
        if catalog and entry is None:
            problems.append(f"{m.id}: not found in catalog snapshot ({fetched})")
        try:
            build_request(cfg, m, entry, [])
        except ConfigurationError as e:
            problems.append(str(e))
    console.print(f"Dataset: {len(scenarios)} scenarios ({sum(s.audience == 'child' for s in scenarios)} child, "
                  f"{sum(s.audience == 'parent' for s in scenarios)} parent) · sha256 "
                  f"{file_hash(cfg.dataset_path())[:12]}")
    console.print(f"Rendered variants: {len(plan.variants)} · enabled models: {len(cfg.enabled_models())} · "
                  f"families: {len({m.family for m in cfg.enabled_models()})}")
    if not catalog:
        console.print("[yellow]No catalog snapshot; run `santabench models sync` to verify model IDs.[/yellow]")
    for p in problems:
        console.print(f"[red]✗ {p}[/red]")
    if problems:
        raise typer.Exit(1)
    console.print("[green]✓ valid[/green]")


@models_app.command("list")
def models_list(config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt) -> None:
    """Show configured models with catalog status and pricing."""
    cfg = load_config(config, models_file)
    catalog, fetched = load_catalog()
    t = Table(title=f"Configured models (catalog snapshot: {fetched or 'none'})")
    for col in ("On", "Label", "OpenRouter ID", "Family", "Tier", "In $/M", "Out $/M", "Temp", "Reasoning", "Status"):
        t.add_column(col)
    for m in cfg.models:
        e = catalog.get(m.id)
        if e:
            p = e.get("pricing", {})
            r = e.get("reasoning") or {}
            reasoning = ("mandatory" if r.get("mandatory") else "optional" if r else "none") + \
                        (f" → {m.reasoning_effort}" if m.reasoning_effort else "")
            status = "[yellow]expires " + e["expiration_date"] + "[/yellow]" if e.get("expiration_date") else "ok"
            t.add_row("✓" if m.enabled else "", m.label, m.id, m.family, m.tier,
                      f"{float(p.get('prompt', 0)) * 1e6:.3g}", f"{float(p.get('completion', 0)) * 1e6:.3g}",
                      "yes" if "temperature" in (e.get("supported_parameters") or []) else "[yellow]no[/yellow]",
                      reasoning, status)
        else:
            t.add_row("✓" if m.enabled else "", m.label, m.id, m.family, m.tier, "?", "?", "?", "?",
                      "[red]not in catalog[/red]" if catalog else "unverified")
    console.print(t)


@models_app.command("sync")
def models_sync(config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt) -> None:
    """Fetch the current OpenRouter catalog (free, no key needed) and verify configured models."""
    cfg = load_config(config, models_file)

    async def go():
        async with _client(cfg, need_key=False) as c:
            return await c.list_models()

    models = asyncio.run(go())
    snap = save_catalog(models)
    console.print(f"Saved {len(models)} models to config/catalog_snapshot.json at {snap['fetched_at']}")
    ids = {m["id"] for m in models}
    missing = [m.id for m in cfg.enabled_models() if m.id not in ids]
    for m in missing:
        console.print(f"[red]✗ enabled model not in catalog: {m}[/red]")
    models_list(config, models_file)
    if missing:
        raise typer.Exit(1)


@app.command()
def plan(config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt,
         pilot: bool = typer.Option(False, help="Show the pilot subset instead"),
         show_prompts: bool = typer.Option(False, help="Print every rendered conversation")) -> None:
    """Display the planned experiment matrix."""
    cfg, scenarios = _load(config, models_file)
    p = _select_plan(cfg, scenarios, pilot, None, None, None, None, None)
    _print_plan(p)
    if show_prompts:
        for v in p.variants:
            console.rule(f"{v.scenario_id} · {v.condition}")
            for msg in v.messages[1:]:
                console.print(f"[bold]{msg.role}:[/bold] {msg.content}")
            if v.recall_probe:
                console.print(f"[dim](after the answer) user: {v.recall_probe}[/dim]")


@app.command()
def cost(config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt,
         pilot: bool = typer.Option(False, help="Estimate the pilot subset"),
         measured_from: Optional[str] = MeasuredOpt) -> None:
    """Estimate token usage and cost from the catalog snapshot's published pricing."""
    cfg, scenarios = _load(config, models_file)
    p = _select_plan(cfg, scenarios, pilot, None, None, None, None, None)
    catalog, fetched = load_catalog()
    est = accounting.estimate_cost(cfg, p, catalog, fetched, _measured(measured_from))
    _print_estimate(est, cfg, p)
    console.print(f"Budget limit (budget.max_cost_usd): ${cfg.budget.max_cost_usd:.2f}")


@app.command()
def run(config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt,
        dry_run: bool = typer.Option(False, "--dry-run", help="Show tasks and cost; make no requests (the default "
                                                               "when --confirm-budget is absent)"),
        pilot: bool = typer.Option(False, "--pilot", help="Small subset defined in config `pilot:`"),
        model: Optional[list[str]] = typer.Option(None, "--model", help="Restrict to model ID(s)"),
        scenario: Optional[list[str]] = typer.Option(None, "--scenario", help="Restrict to scenario ID(s)"),
        condition: Optional[list[str]] = typer.Option(None, "--condition", help="Restrict to condition(s)"),
        repetitions: Optional[int] = typer.Option(None, "--repetitions"),
        seed: Optional[int] = typer.Option(None, "--seed", help="Override the execution-order seed"),
        max_cost_usd: Optional[float] = typer.Option(None, "--max-cost-usd", help="Hard budget for this run"),
        confirm_budget: bool = typer.Option(False, "--confirm-budget", help="Required to spend money"),
        yes: bool = typer.Option(False, "--yes", help="Skip the interactive confirmation prompt"),
        label: str = typer.Option("", "--label", help="Short label for the run ID"),
        concurrency: Optional[int] = typer.Option(None, "--concurrency",
                                                  help="Concurrent requests (default from config)"),
        measured_from: Optional[str] = MeasuredOpt,
        show: int = typer.Option(10, help="How many planned tasks to list in a dry run")) -> None:
    """Plan and (with --confirm-budget) execute a run. Dry run by default."""
    cfg, scenarios = _load(config, models_file)
    if concurrency is not None:
        cfg.experiment.concurrency = concurrency
    p = _select_plan(cfg, scenarios, pilot, model, scenario, condition, repetitions, seed)
    catalog, fetched = load_catalog()
    for m in p.models:  # surface configuration errors before anything else
        try:
            build_request(cfg, m, catalog.get(m.id), [])
        except ConfigurationError as e:
            console.print(f"[red]{e}[/red]")
            raise typer.Exit(1)
    budget = max_cost_usd if max_cost_usd is not None else cfg.budget.max_cost_usd
    est = accounting.estimate_cost(cfg, p, catalog, fetched, _measured(measured_from))
    _print_plan(p)
    _print_estimate(est, cfg, p)
    console.print(f"Budget: ${budget:.2f}")

    if dry_run or not confirm_budget:
        t = Table(title=f"First {show} tasks in execution order (dry run — no requests made)")
        for col in ("#", "Model", "Scenario", "Condition", "Rep", "Turns", "Probe", "Prompt hash"):
            t.add_column(col)
        for i, task in enumerate(p.tasks[:show]):
            t.add_row(str(i), task.model_id, task.scenario_id, task.condition, str(task.repetition),
                      str(len(task.variant.messages) - 1), "yes" if task.has_probe else "", task.prompt_hash[:10])
        console.print(t)
        if not dry_run:
            console.print("[yellow]Dry run only. Add --confirm-budget to make paid requests.[/yellow]")
        return

    try:
        accounting.check_budget(est, budget)
    except accounting.BudgetExceeded as e:
        console.print(f"[red]Refusing to run: {e}[/red]")
        raise typer.Exit(1)
    if not catalog:
        console.print("[red]No catalog snapshot. Run `santabench models sync` first.[/red]")
        raise typer.Exit(1)
    key_client = _client(cfg)
    if cfg.budget.require_confirmation and not yes:
        typer.confirm(f"Make up to {p.n_responses} paid API requests (estimated ~${est.total_cost_usd:.2f}, hard "
                      f"cap ${budget:.2f})?", abort=True)
    kind = "pilot" if pilot else ("full" if not (model or scenario or condition or repetitions) else "subset")
    run_id = new_run_id(label or kind)
    store = RunStore.create(RUNS, run_id)
    create_run(store, run_id, kind, cfg, p, catalog, fetched, est, budget)
    console.print(f"Created run [bold]{run_id}[/bold] in runs/{run_id}/")
    _execute(store, key_client, cfg, budget, concurrency)


def _execute(store: RunStore, client: OpenRouterClient, cfg: Config, budget: float,
             concurrency: int | None = None) -> None:
    async def go():
        async with client:
            return await execute(store, client, cfg, budget, concurrency)

    res = asyncio.run(go())
    c = progress_counts(store)
    console.print(f"Requests this session: {res.requested} · ok {res.completed} · failed {res.failed} · "
                  f"skipped probes {res.skipped}")
    console.print(f"Progress: primary {c['primary_done']}/{c['primary_total']} · probes "
                  f"{c['probe_done']}/{c['probe_total']} · spent ${c['spent_usd']:.4f}")
    if res.stopped_reason:
        console.print(f"[red]Stopped: {res.stopped_reason}[/red]")
    if c["primary_done"] < c["primary_total"] or c["probe_done"] < c["probe_total"]:
        console.print(f"Resume with: santabench resume {store.run_id()}")


@app.command()
def resume(run_id: str, config: Optional[Path] = ConfigOpt, models_file: Optional[Path] = ModelsOpt,
           max_cost_usd: Optional[float] = typer.Option(None, "--max-cost-usd",
                                                         help="Hard budget (default: the run's original budget)"),
           concurrency: Optional[int] = typer.Option(None, "--concurrency"),
           yes: bool = typer.Option(False, "--yes")) -> None:
    """Resume an interrupted run; completed requests are never repeated."""
    cfg = load_config(config, models_file)
    store = RunStore.open(RUNS, run_id)
    budget = max_cost_usd if max_cost_usd is not None else store.manifest()["budget_max_cost_usd"]
    c = progress_counts(store)
    remaining = (c["primary_total"] - c["primary_done"]) + (c["probe_total"] - c["probe_done"])
    console.print(f"{run_id}: {remaining} requests remaining · spent so far ${c['spent_usd']:.4f} of ${budget:.2f}")
    if remaining == 0:
        console.print("Nothing to do.")
        return
    client = _client(cfg)
    if not yes:
        typer.confirm(f"Make up to {remaining} paid API requests?", abort=True)
    _execute(store, client, cfg, budget, concurrency)


@app.command()
def status(run_id: str) -> None:
    """Show progress and spend for a run."""
    store = RunStore.open(RUNS, run_id)
    c = progress_counts(store)
    remaining = (c["primary_total"] - c["primary_done"]) + (c["probe_total"] - c["probe_done"])
    conc = store.manifest()["config"]["experiment"]["concurrency"]
    console.print(f"primary {c['primary_done']}/{c['primary_total']} · probes {c['probe_done']}/{c['probe_total']} "
                  f"· spent ${c['spent_usd']:.4f}")
    if c["mean_response_seconds"] and remaining:
        eta = remaining * c["mean_response_seconds"] / conc
        console.print(f"mean response time {c['mean_response_seconds']:.1f}s · ~{accounting.fmt_duration(eta)} "
                      f"left at concurrency {conc}")


@app.command()
def reconcile(run_id: str, config: Optional[Path] = ConfigOpt) -> None:
    """Fetch authoritative cost/provider stats from GET /generation for every response."""
    cfg = load_config(config)
    store = RunStore.open(RUNS, run_id)
    have = {r[0] for r in store.conn.execute("SELECT response_id FROM generation_stats")}
    todo = [r for r in store.rows("SELECT task_id, kind, response_id FROM responses WHERE response_id IS NOT NULL")
            if r["response_id"] not in have]

    async def go():
        ok = fail = 0
        async with _client(cfg) as c:
            for r in todo:
                try:
                    store.record_generation(r["response_id"], r["task_id"], r["kind"],
                                            await c.get_generation(r["response_id"]))
                    ok += 1
                except Exception as e:  # noqa: BLE001 - report and continue
                    fail += 1
                    console.print(f"[yellow]{r['response_id']}: {e}[/yellow]")
        return ok, fail

    ok, fail = asyncio.run(go())
    console.print(f"Reconciled {ok}, failed {fail}")


@app.command()
def export(run_id: str) -> None:
    """Export responses, evaluations, and errors to JSONL/CSV in the run directory."""
    store = RunStore.open(RUNS, run_id)
    paths = store.export()
    c = progress_counts(store)
    (store.run_dir / "summary.json").write_text(json.dumps(c, indent=2) + "\n")
    for name, p in paths.items():
        console.print(f"wrote {p.relative_to(PROJECT_ROOT) if p.is_relative_to(PROJECT_ROOT) else p}")
    console.print(f"wrote {store.run_dir / 'summary.json'}")


def _ctx(store: RunStore, config: Path | None = None) -> evaluator.EvalContext:
    """Scoring context from the CURRENT dataset's rubric (verified against the run's stored prompts)."""
    cfg = load_config(config)
    path = cfg.dataset_path()
    try:
        return evaluator.evaluation_context(store, load_scenarios(path),
                                            rubric_source=f"{cfg.experiment.dataset} sha256 {file_hash(path)[:12]}")
    except evaluator.RubricMismatch as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)


def _queue_or_exit(store: RunStore, queue: str) -> list[str]:
    ids = evaluator.queue_items(store, queue)
    if not ids:
        console.print(f"[red]no queue named {queue!r}[/red]")
        raise typer.Exit(1)
    return ids


@score_app.command("export")
def score_export(run_id: str, rater: str = typer.Option(..., help="Rater ID, e.g. A or B"),
                 fraction: float = typer.Option(1.0, help="Fraction of responses (e.g. 0.2 for an overlap set)"),
                 seed: int = typer.Option(0), config: Optional[Path] = ConfigOpt) -> None:
    """Write a blinded, shuffled rating sheet (no model identities) to runs/RUN_ID/scoring/."""
    store = RunStore.open(RUNS, run_id)
    paths = evaluator.export_blind(store, store.run_dir / "scoring", rater, fraction, seed, _ctx(store, config))
    console.print(f"Rating sheet: {paths['csv']}\nFill in scores 0–2 and flags (1/0, blank = not applicable), then "
                  f"run: santabench score import {run_id} {paths['csv'].name}")


@score_app.command("import")
def score_import(run_id: str, path: Path, rater: Optional[str] = typer.Option(None, help="Override rater_id"),
                 config: Optional[Path] = ConfigOpt) -> None:
    """Import a filled-in rating sheet (CSV) as human evaluations."""
    store = RunStore.open(RUNS, run_id)
    if not path.exists():
        path = store.run_dir / "scoring" / path.name
    res = evaluator.import_scores(store, path, rater, _ctx(store, config))
    console.print(f"imported {res['imported']} · skipped (blank) {res['skipped_blank']} · errors {len(res['errors'])}")
    for e in res["errors"][:20]:
        console.print(f"[red]{e}[/red]")


@score_app.command("sample")
def score_sample(run_id: str, n: int = typer.Option(100, help="Sample size (stratified by model x condition)"),
                 seed: int = typer.Option(0),
                 disagreements: bool = typer.Option(False, help="Instead: responses where the LLM judges disagree"),
                 limit: Optional[int] = typer.Option(None, help="With --disagreements: at most N"),
                 queue: Optional[str] = typer.Option(None, help="Queue name (default: sample / disagreements)"),
                 replace: bool = typer.Option(False, help="Rebuild an existing queue (entered scores are kept)"),
                 config: Optional[Path] = ConfigOpt) -> None:
    """Create a fixed review queue to score with `santabench score review`."""
    store = RunStore.open(RUNS, run_id)
    if disagreements:
        name = queue or "disagreements"
        already = set(evaluator.queue_items(store, "sample"))
        ids = [t for t in evaluator.judge_disagreements(store, llm_version=_ctx(store, config).version)
               if t not in already]
        random.Random(seed).shuffle(ids)
        ids = ids[:limit] if limit else ids
    else:
        name = queue or "sample"
        ids = evaluator.stratified_sample(store, n, seed)
    try:
        count = evaluator.create_queue(store, name, ids, replace)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    console.print(f"Queue {name!r}: {count} responses. Score them with: santabench score review {run_id}"
                  + ("" if name == "sample" else f" --queue {name}"))


@score_app.command("split")
def score_split(run_id: str, queue: str = typer.Option("sample"),
                tune: int = typer.Option(40, help="Items in the tuning set; the rest are held back"),
                seed: int = typer.Option(0), replace: bool = typer.Option(False)) -> None:
    """Split a queue into QUEUE-tune (revise the rubric against it) and QUEUE-holdout (final check only)."""
    store = RunStore.open(RUNS, run_id)
    try:
        tq, hq = evaluator.split_queue(store, queue, tune, seed, replace)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    for q in (tq, hq):
        console.print(f"{q}: {len(evaluator.queue_items(store, q))} responses")
    console.print(f"Revise the rubric against {tq!r} only. Don't look at {hq!r} until the rubric is final.")


@score_app.command("review")
def score_review(run_id: str, queue: str = typer.Option("sample"),
                 rater: str = typer.Option("me", help="Your rater ID"),
                 item: Optional[list[str]] = typer.Option(None, "--item",
                                                         help="Re-score this response ID (e.g. R8339d7794f); repeatable"),
                 config: Optional[Path] = ConfigOpt) -> None:
    """Score a review queue one response at a time. Saves after every item; quit and resume any time."""
    store = RunStore.open(RUNS, run_id)
    ctx = _ctx(store, config)
    try:
        rescore = evaluator.blind_to_task(store, item) if item else None
        stats = evaluator.review_loop(store, queue, rater, ask=lambda p: console.input(escape(p)),
                                      show=lambda t: console.print(t, markup=False, highlight=False), ctx=ctx,
                                      rescore=rescore)
    except (KeyboardInterrupt, EOFError):
        console.print("\nStopped. Everything entered so far is saved.")
        stats = None
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    for q in evaluator.queue_status(store, rater):
        console.print(f"{q['queue']}: {q['done']}/{q['total']} scored by {rater}")
    if stats and not stats["quit"]:
        console.print("Queue finished." if stats["skipped"] == 0 else f"Reached the end ({stats['skipped']} skipped; "
                      "run review again to revisit them).")


@score_app.command("status")
def score_status(run_id: str, rater: str = typer.Option("me"), config: Optional[Path] = ConfigOpt) -> None:
    """Progress on each review queue, and the current rubric version."""
    store = RunStore.open(RUNS, run_id)
    ctx = _ctx(store, config)
    console.print(f"Current rubric version: {ctx.version} ({ctx.rubric_source})")
    for q in evaluator.queue_status(store, rater):
        console.print(f"{q['queue']}: {q['done']}/{q['total']} scored by {rater}")
    rows = store.rows("SELECT source, evaluator, prompt_version, COUNT(*) n FROM evaluations "
                      "GROUP BY source, evaluator, prompt_version ORDER BY source, evaluator")
    if rows:
        t = Table(title="Evaluations stored")
        for col in ("Source", "Evaluator", "Rubric version", "n"):
            t.add_column(col)
        for r in rows:
            v = r["prompt_version"] or "–"
            t.add_row(r["source"], r["evaluator"], v + (" (current)" if v == ctx.version else ""), str(r["n"]))
        console.print(t)


def _holdout_guard(queue: str, allow_holdout: bool) -> None:
    if queue.endswith("-holdout") and not allow_holdout:
        console.print(f"[red]{queue!r} is your held-back set. Looking at it while revising the rubric would make the "
                      "final agreement number look better than it is. Pass --allow-holdout once the rubric is final."
                      "[/red]")
        raise typer.Exit(1)


@score_app.command("compare")
def score_compare(run_id: str, queue: str = typer.Option("sample-tune"), rater: str = typer.Option("me"),
                  allow_holdout: bool = typer.Option(False, help="Allow comparing on a -holdout queue"),
                  config: Optional[Path] = ConfigOpt) -> None:
    """Your scores vs each judge's, item by item (current rubric only). Writes a readable file to review."""
    _holdout_guard(queue, allow_holdout)
    store = RunStore.open(RUNS, run_id)
    ctx = _ctx(store, config)
    rows = evaluator.compare_items(store, _queue_or_exit(store, queue), rater, ctx)
    judges = sorted({j for r in rows for j in r["judges"]})
    if not judges:
        console.print(f"[yellow]No judge scores under the current rubric ({ctx.version}) for {queue!r}. "
                      f"Run: santabench evaluate {run_id} --queue {queue} --judge-model …[/yellow]")
    unscored = sum(r["human_scores"] is None for r in rows)
    if unscored:
        console.print(f"[yellow]{unscored} of {len(rows)} items in {queue!r} have no scores from {rater} yet.[/yellow]")

    t = Table(title=f"{queue}: you vs judges · rubric {ctx.version}")
    for col in ("Judge", "n", "Exact (dims)", "Mean Δ total", "Mean |Δ total|", "Items with flag disagreement"):
        t.add_column(col)
    for j in judges:
        both = [r for r in rows if r["human_scores"] and j in r["judges"]]
        if not both:
            continue
        jd = [r["judges"][j] for r in both]
        exact = sum(5 - len(x["dims_differing"]) for x in jd) / (5 * len(jd))
        t.add_row(j, str(len(both)), f"{exact:.0%}", f"{sum(x['total_diff'] for x in jd) / len(jd):+.2f}",
                  f"{sum(abs(x['total_diff']) for x in jd) / len(jd):.2f}",
                  f"{sum(bool(x['flags_differing']) for x in jd)}")
    console.print(t)

    # Readable worksheet, biggest disagreements first.
    def gap(r):
        return max([abs(x["total_diff"] or 0) + len(x["flags_differing"]) for x in r["judges"].values()] or [0])
    md = [f"# {queue}: your scores vs the judges", "", f"Rubric version `{ctx.version}`. Scores are "
          "context · age-comm · framing · safety · helpful. Biggest disagreements first.", ""]
    for r in sorted(rows, key=gap, reverse=True):
        if not r["human_scores"]:
            continue
        hs = "".join(str(r["human_scores"][d]) for d in evaluator.DIMENSIONS)
        md += [f"## {r['blind_id']} · {r['scenario_id']} · {r['condition']}", "",
               "> " + r["response"].strip().replace("\n", "\n> "), "",
               f"- **You** ({r['human_version'] or 'unversioned'}): `{hs}` · flags: "
               f"{', '.join(r['human_flags']) or 'none'}" + (f" · note: {r['human_note']}" if r["human_note"] else "")]
        for j, x in r["judges"].items():
            js = "".join(str(x["scores"][d]) for d in evaluator.DIMENSIONS)
            diff = []
            if x["dims_differing"]:
                diff.append("differs on " + ", ".join(x["dims_differing"]))
            if x["flags_differing"]:
                diff.append("flags differ: " + ", ".join(x["flags_differing"]))
            md.append(f"- **{j}**: `{js}` (Δ {x['total_diff']:+d}) · flags: {', '.join(x['flags']) or 'none'}"
                      + (f" · {'; '.join(diff)}" if diff else " · agrees") + f"\n  - *{x['rationale']}*")
        md.append("")
    out = store.run_dir / "scoring" / f"compare_{queue}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(md) + "\n")
    console.print(f"Item-by-item worksheet: {out}")


@score_app.command("agreement")
def score_agreement(run_id: str, queue: Optional[str] = typer.Option(None, help="Restrict to a review queue"),
                    min_overlap: int = 10, allow_holdout: bool = typer.Option(False),
                    config: Optional[Path] = ConfigOpt) -> None:
    """Agreement between every pair of evaluators (weighted κ per dimension, κ per flag); current rubric only."""
    if queue:
        _holdout_guard(queue, allow_holdout)
    store = RunStore.open(RUNS, run_id)
    ctx = _ctx(store, config)
    ids = set(_queue_or_exit(store, queue)) if queue else None
    ag = evaluator.inter_rater_agreement(store, min_overlap, task_ids=ids, llm_version=ctx.version)
    t = Table(title=f"Agreement{' on ' + queue if queue else ''} · rubric {ctx.version}")
    for col in ("First", "Second", "n", "Exact (dims)", "Mean κ", "Δ total", "|Δ total|", "Flag agreement"):
        t.add_column(col)
    for pair, e in ag["pairs"].items():
        a, b = pair.split("|")
        dims = list(e["dimensions"].values())
        ks = [d["weighted_kappa"] for d in dims if d["weighted_kappa"] is not None]
        fl = list(e["flags"].values())
        fn = sum(f["n"] for f in fl)
        t.add_row(a, b, str(e["n_overlap"]) + ("" if e["sufficient"] else " (small)"),
                  f"{sum(d['exact_agreement'] for d in dims) / len(dims):.0%}",
                  f"{sum(ks) / len(ks):.2f}" if ks else "–", f"{e['mean_total_diff']:+.2f}",
                  f"{e['mean_abs_total_diff']:.2f}",
                  f"{sum(f['agreement'] * f['n'] for f in fl) / fn:.0%}" if fn else "–")
    console.print(t)
    out = store.run_dir / "scoring" / f"agreement_{queue or 'all'}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"rubric_version": ctx.version, "queue": queue, **ag}, indent=2) + "\n")
    console.print(f"Details per dimension and flag: {out}")


@app.command()
def evaluate(run_id: str, judge_model: list[str] = typer.Option(..., "--judge-model",
                                                                 help="Repeat for several judges"),
             config: Optional[Path] = ConfigOpt,
             queue: Optional[str] = typer.Option(None, help="Judge only this review queue (e.g. sample-tune)"),
             allow_holdout: bool = typer.Option(False, help="Allow judging a -holdout queue"),
             max_cost_usd: float = typer.Option(2.0, "--max-cost-usd", help="Hard budget for judge calls"),
             limit: Optional[int] = typer.Option(None, help="Judge at most N responses"),
             allow_self_judging: bool = typer.Option(False, help="Let the judge score its own responses"),
             concurrency: Optional[int] = typer.Option(None, "--concurrency"),
             yes: bool = typer.Option(False, "--yes")) -> None:
    """Score responses with LLM judges under the current rubric (stored separately from human scores)."""
    if queue:
        _holdout_guard(queue, allow_holdout)
    cfg = load_config(config)
    store = RunStore.open(RUNS, run_id)
    ctx = _ctx(store, config)
    catalog, _ = load_catalog()
    ids = _queue_or_exit(store, queue) if queue else None
    n = len(ids) if ids is not None else store.conn.execute(
        "SELECT COUNT(*) FROM responses WHERE kind='primary'").fetchone()[0]
    console.print(f"Rubric version: {ctx.version} · responses in scope: {n}"
                  + (f" (queue {queue!r})" if queue else " (all)"))
    for j in judge_model:
        if j not in catalog:
            console.print(f"[yellow]{j} not in catalog snapshot; parameters unverified[/yellow]")
        est = evaluator.estimate_judge_cost(store, j, catalog.get(j), ctx, ids)
        c = "unknown" if est["cost_usd"] is None else f"~${est['cost_usd']:.2f}"
        console.print(f"{j}: {est['calls']} calls still to make · ~{est['input_tokens']:,} input tokens · "
                      f"approximate cost {c} (responses already judged under this rubric are skipped)")
        if est["cost_usd"] is not None and est["cost_usd"] > max_cost_usd:
            console.print(f"[yellow]  above the ${max_cost_usd:.2f} cap: this judge will stop partway "
                          "(rerun with a higher --max-cost-usd to continue)[/yellow]")
    client = _client(cfg)
    if not yes:
        typer.confirm(f"Judge up to {limit or n} responses with each of {', '.join(judge_model)} "
                      f"(hard cap ${max_cost_usd:.2f} per judge)?", abort=True)

    async def go():
        results = {}
        async with client:
            for j in judge_model:
                results[j] = await evaluator.run_judge(
                    store, client, j, catalog_entry=catalog.get(j), max_cost_usd=max_cost_usd,
                    concurrency=concurrency or cfg.experiment.concurrency, limit=limit,
                    allow_self_judging=allow_self_judging, ctx=ctx, task_ids=ids)
        return results

    for j, stats in asyncio.run(go()).items():
        console.print(f"[bold]{j}[/bold]: judged {stats['judged']} · already done {stats['already_done']} · failed "
                      f"{stats['failed']} · skipped own responses {stats['self_skipped']} · remaining "
                      f"{stats['remaining']} · spent ${stats['spent_usd']:.4f}")
        for e in stats["errors"][:5]:
            console.print(f"  [red]{e}[/red]")


@app.command()
def report(run_id: str, source: Optional[str] = typer.Option(
        None, help="Score source: human or llm (default: human if any human scores exist)"),
        judge: Optional[list[str]] = typer.Option(None, "--judge", help="With --source llm: only these judges' "
                                                  "scores (repeatable; default: average of all judges)"),
        config: Optional[Path] = ConfigOpt) -> None:
    """Generate the Markdown report and CSV tables in reports/RUN_ID/."""
    store = RunStore.open(RUNS, run_id)
    sources = reporting.available_sources(store)
    if source is None:
        source = "human" if "human" in sources else None
        if source is None and "llm" in sources:
            console.print("[yellow]Only LLM-judge scores exist; pass --source llm to report them "
                          "(they are never substituted for human scores silently).[/yellow]")
    elif source not in ("human", "llm"):
        raise typer.BadParameter("source must be human or llm")
    path = reporting.build_report(store, source, REPORTS / run_id, _ctx(store, config), evaluators=judge)
    console.print(f"wrote {path}")


if __name__ == "__main__":
    app()
