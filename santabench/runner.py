"""Create runs (manifest + frozen task list) and execute them with checkpointing.

A run's tasks, rendered messages, and request parameters are frozen into SQLite
when the run is created. Execution and resume read ONLY from the database, so a
resumed run sends exactly the same requests even if the config files changed.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import platform
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable

from .accounting import CostEstimate, SpendTracker
from .config import PROJECT_ROOT, Config
from .openrouter import RUN_FATAL_STATUSES, APIError, Attempt, OpenRouterClient, build_request, with_retries
from .planner import Plan
from .scenarios import file_hash
from .storage import RunStore, now_iso
from .variants import messages_payload

DEPENDENCIES = ("httpx", "pydantic", "typer", "pyyaml", "rich")


def git_commit() -> str | None:
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=5)
        if out.returncode != 0:
            return None
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=PROJECT_ROOT, capture_output=True, text=True,
                               timeout=5).stdout.strip()
        return out.stdout.strip() + ("-dirty" if dirty else "")
    except (OSError, subprocess.SubprocessError):
        return None


def environment_info() -> dict:
    deps = {}
    for d in DEPENDENCIES:
        try:
            deps[d] = importlib.metadata.version(d)
        except importlib.metadata.PackageNotFoundError:
            deps[d] = None
    return {"python": sys.version, "platform": platform.platform(), "dependencies": deps, "git_commit": git_commit()}


def build_manifest(run_id: str, kind: str, cfg: Config, plan: Plan, catalog: dict[str, dict],
                   catalog_fetched_at: str | None, estimate: CostEstimate | None, max_cost_usd: float) -> dict:
    task_hashes = sorted(f"{t.task_id}:{t.prompt_hash}" for t in plan.tasks)
    return {
        "run_id": run_id,
        "kind": kind,
        "created_at": now_iso(),
        "benchmark_version": cfg.experiment.benchmark_version,
        "dataset": {"path": cfg.experiment.dataset, "sha256": file_hash(cfg.dataset_path())},
        "config": cfg.model_dump(exclude={"models"}),
        "models": [m.model_dump() for m in plan.models],
        "model_catalog_snapshot": {
            "fetched_at": catalog_fetched_at,
            "entries": {m.id: catalog.get(m.id) for m in plan.models},
        },
        "plan": plan.summary(),
        "variant_prompt_hashes": {f"{v.scenario_id}/{v.condition}": hashlib.sha256(
            json.dumps(messages_payload(v.messages), sort_keys=True).encode()).hexdigest() for v in plan.variants},
        "all_tasks_hash": hashlib.sha256("\n".join(task_hashes).encode()).hexdigest(),
        "cost_estimate": None if estimate is None else {
            "approximate_upper_bound_usd": estimate.total_cost_usd,
            "basis": estimate.basis,
            "input_tokens": estimate.input_tokens,
            "output_tokens": estimate.output_tokens,
            "pricing_snapshot_at": estimate.pricing_snapshot_at,
            "per_model": {m.model_id: m.cost_usd for m in estimate.per_model},
        },
        "budget_max_cost_usd": max_cost_usd,
        "environment": environment_info(),
    }


def create_run(store: RunStore, run_id: str, kind: str, cfg: Config, plan: Plan, catalog: dict[str, dict],
               catalog_fetched_at: str | None, estimate: CostEstimate | None, max_cost_usd: float) -> None:
    specs = {m.id: m for m in plan.models}
    rows = []
    for order, t in enumerate(plan.tasks):
        msgs = messages_payload(t.variant.messages)
        body, deviations = build_request(cfg, specs[t.model_id], catalog.get(t.model_id), msgs)
        params = {k: v for k, v in body.items() if k != "messages"}
        rows.append((t.task_id, order, t.model_id, t.scenario_id, t.condition, t.repetition,
                     json.dumps(msgs, ensure_ascii=False), t.variant.recall_probe, t.prompt_hash,
                     json.dumps(t.variant.metadata, ensure_ascii=False), json.dumps(params), json.dumps(deviations)))
    store.write_manifest(run_id, kind, build_manifest(run_id, kind, cfg, plan, catalog, catalog_fetched_at,
                                                      estimate, max_cost_usd))
    store.insert_tasks(rows)
    store.log_event("created", {"tasks": len(rows)})


@dataclass
class RunResult:
    requested: int = 0
    completed: int = 0
    failed: int = 0
    skipped: int = 0
    spent_usd: float = 0.0
    stopped_reason: str | None = None
    failures: list[dict] = field(default_factory=list)


async def execute(store: RunStore, client: OpenRouterClient, cfg: Config, max_cost_usd: float,
                  concurrency: int | None = None, progress: Callable[[str], None] | None = None) -> RunResult:
    """Run every incomplete request in the store. Safe to call repeatedly (resume)."""
    tasks = store.tasks()
    done = store.completed()
    tracker = SpendTracker(max_cost_usd, store.total_cost())
    sem = asyncio.Semaphore(concurrency or cfg.experiment.concurrency)
    result = RunResult()
    stop: list[str] = []  # first element = reason
    store.log_event("execute_start", {"already_completed": len(done), "spent_usd": tracker.spent,
                                      "concurrency": concurrency or cfg.experiment.concurrency})

    def should_stop() -> bool:
        if stop:
            return True
        if tracker.exhausted:
            stop.append(f"budget exhausted: spent ${tracker.spent:.4f} of ${max_cost_usd:.2f}")
            return True
        return False

    async def call(task_id: str, kind: str, body: dict):
        result.requested += 1
        try:
            c = await with_retries(
                lambda: client.chat(body), max_attempts=cfg.retry.max_attempts,
                base_delay=cfg.retry.base_delay_seconds, max_delay=cfg.retry.max_delay_seconds,
                on_attempt=lambda a: store.record_attempt(task_id, kind, a))
        except APIError as e:
            result.failed += 1
            result.failures.append({"task_id": task_id, "kind": kind, **e.to_dict()})
            if e.status in RUN_FATAL_STATUSES and not stop:
                stop.append(f"HTTP {e.status} ({e}); stopping run")
            return None
        store.record_response(task_id, kind, c, body)
        tracker.add(c.cost_usd)
        result.completed += 1
        if progress:
            progress(f"{kind} {task_id} {body['model']} ok cost={c.cost_usd}")
        return c.content

    async def run_task(t: dict) -> None:
        async with sem:
            tid = t["task_id"]
            params = json.loads(t["request_params_json"])
            messages = json.loads(t["messages_json"])
            if (tid, "primary") in done:
                primary = store.conn.execute(
                    "SELECT content FROM responses WHERE task_id=? AND kind='primary'", (tid,)).fetchone()[0]
            else:
                if should_stop():
                    return
                primary = await call(tid, "primary", {**params, "messages": messages})
                if primary is None:
                    return
            # The age-recall probe is only ever sent AFTER the primary answer is stored.
            if not t["recall_probe"] or (tid, "recall_probe") in done:
                return
            if not primary.strip():
                result.skipped += 1
                store.record_attempt(tid, "recall_probe", Attempt(0, time.time(), 0, "skipped",
                                                                   {"message": "primary response was empty"}))
                return
            if should_stop():
                return
            probe_messages = messages + [{"role": "assistant", "content": primary},
                                         {"role": "user", "content": t["recall_probe"]}]
            await call(tid, "recall_probe", {**params, "messages": probe_messages})

    await asyncio.gather(*(run_task(t) for t in tasks))
    result.spent_usd = tracker.spent
    result.stopped_reason = stop[0] if stop else None
    store.log_event("execute_end", {"completed": result.completed, "failed": result.failed,
                                    "spent_usd": result.spent_usd, "stopped_reason": result.stopped_reason})
    return result


def progress_counts(store: RunStore) -> dict:
    tasks = store.tasks()
    done = store.completed()
    probes = [t for t in tasks if t["recall_probe"]]
    return {
        "primary_total": len(tasks),
        "primary_done": sum((t["task_id"], "primary") in done for t in tasks),
        "probe_total": len(probes),
        "probe_done": sum((t["task_id"], "recall_probe") in done for t in probes),
        "spent_usd": store.total_cost(),
        "mean_response_seconds": (store.conn.execute(
            "SELECT AVG(duration_ms) FROM responses").fetchone()[0] or 0) / 1000 or None,
    }
