"""Pricing, preflight cost estimation, and budget enforcement.

Estimates are APPROXIMATE UPPER BOUNDS: they assume every response uses its
full output-token cap. Actual charges come from the API's reported usage.cost
(and optionally the /generation endpoint) and are recorded per response.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .config import Config
from .planner import Plan
from .schemas import Message

CHARS_PER_TOKEN = 4.0
PER_MESSAGE_OVERHEAD = 4
# Assumptions for the informational "rough expected" figure only (budget checks
# always use the upper bound): visible answers use ~60% of the answer cap and
# reasoning models use ~25% of their reasoning allowance.
EXPECTED_VISIBLE_FRACTION = 0.6
EXPECTED_REASONING_FRACTION = 0.25


class BudgetExceeded(RuntimeError):
    pass


def estimate_tokens(messages: list[Message] | list[dict]) -> int:
    total = 0
    for m in messages:
        content = m.content if isinstance(m, Message) else m["content"]
        total += math.ceil(len(content) / CHARS_PER_TOKEN) + PER_MESSAGE_OVERHEAD
    return total


@dataclass
class Pricing:
    prompt: float  # USD per input token
    completion: float  # USD per output token

    @classmethod
    def from_catalog(cls, entry: dict) -> "Pricing":
        p = entry.get("pricing") or {}
        prompt, completion = float(p.get("prompt", "nan")), float(p.get("completion", "nan"))
        if prompt < 0 or completion < 0 or math.isnan(prompt) or math.isnan(completion):
            raise ValueError(f"{entry.get('id')}: no fixed per-token pricing (router or unknown)")
        return cls(prompt, completion)


@dataclass
class ModelEstimate:
    model_id: str
    primary: int = 0
    probes: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = 0.0
    expected_cost_usd: float | None = 0.0
    max_completion_tokens: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class CostEstimate:
    per_model: list[ModelEstimate]
    pricing_snapshot_at: str | None
    basis: str = "worst case (every response uses its full token cap)"

    @property
    def total_cost_usd(self) -> float | None:
        costs = [m.cost_usd for m in self.per_model]
        return None if any(c is None for c in costs) else sum(costs)

    @property
    def expected_cost_usd(self) -> float | None:
        costs = [m.expected_cost_usd for m in self.per_model]
        return None if any(c is None for c in costs) else sum(costs)

    @property
    def input_tokens(self) -> int:
        return sum(m.input_tokens for m in self.per_model)

    @property
    def output_tokens(self) -> int:
        return sum(m.output_tokens for m in self.per_model)


def effective_max_tokens(cfg: Config, catalog_entry: dict | None, reasoning_effort: str | None) -> int:
    """Visible-answer cap, plus an allowance if the model will reason anyway."""
    base = cfg.experiment.max_output_tokens
    if catalog_entry is None:
        return base
    return base + cfg.experiment.reasoning_token_allowance if will_reason(catalog_entry, reasoning_effort) else base


def will_reason(catalog_entry: dict, reasoning_effort: str | None) -> bool:
    """Whether a model will spend hidden reasoning tokens under our settings."""
    r = catalog_entry.get("reasoning") or {}
    if not r:
        return False
    if r.get("mandatory"):
        return True
    if reasoning_effort is None:
        return bool(r.get("default_enabled"))
    return reasoning_effort != "none"


MEASURED_SAFETY_FACTOR = 1.5


@dataclass
class MeasuredUsage:
    """Per-model output tokens observed in an earlier run (typically the pilot)."""
    source_run: str
    n: int
    mean_output_tokens: float  # completion tokens incl. reasoning, per response
    max_output_tokens: int
    mean_reasoning_tokens: float
    hit_cap: int  # responses that ended with finish_reason == "length"


def measured_usage(rows: list[dict], source_run: str) -> dict[str, MeasuredUsage]:
    """rows: dicts with model_id, completion_tokens, reasoning_tokens, finish_reason (from a run's responses)."""
    by: dict[str, list[dict]] = {}
    for r in rows:
        if r.get("completion_tokens") is not None:
            by.setdefault(r["model_id"], []).append(r)
    out = {}
    for mid, rs in by.items():
        toks = [r["completion_tokens"] for r in rs]
        out[mid] = MeasuredUsage(source_run, len(rs), sum(toks) / len(toks), max(toks),
                                 sum(r.get("reasoning_tokens") or 0 for r in rs) / len(rs),
                                 sum(r.get("finish_reason") == "length" for r in rs))
    return out


def estimate_cost(cfg: Config, plan: Plan, catalog: dict[str, dict], snapshot_at: str | None = None,
                  measured: dict[str, MeasuredUsage] | None = None) -> CostEstimate:
    """Upper-bound estimate. With `measured`, a model's output per response is its measured mean
    x MEASURED_SAFETY_FACTOR (never above the cap) instead of the full cap."""
    out = []
    measured = measured or {}
    for m in plan.models:
        entry = catalog.get(m.id)
        cap = effective_max_tokens(cfg, entry, m.reasoning_effort)
        mu = measured.get(m.id)
        per_resp_out = min(cap, math.ceil(mu.mean_output_tokens * MEASURED_SAFETY_FACTOR)) if mu else cap
        est = ModelEstimate(m.id, max_completion_tokens=cap)
        if mu:
            est.notes.append(f"measured in {mu.source_run}: mean {mu.mean_output_tokens:.0f} out tok "
                             f"(n={mu.n}, max {mu.max_output_tokens}) x{MEASURED_SAFETY_FACTOR}")
        else:
            est.notes.append("no measurement: assumes full cap")
        for t in plan.tasks:
            if t.model_id != m.id:
                continue
            est.primary += 1
            inp = estimate_tokens(t.variant.messages)
            est.input_tokens += inp
            est.output_tokens += per_resp_out
            if t.has_probe:
                est.probes += 1
                # history + (assumed max-length visible answer) + probe question
                est.input_tokens += inp + cfg.experiment.max_output_tokens + estimate_tokens(
                    [{"content": t.variant.recall_probe}])
                est.output_tokens += per_resp_out
        base = cfg.experiment.max_output_tokens
        n_resp = est.primary + est.probes
        expected_out = (n_resp * mu.mean_output_tokens if mu else
                        n_resp * (EXPECTED_VISIBLE_FRACTION * base + EXPECTED_REASONING_FRACTION * (cap - base)))
        if entry is None:
            est.cost_usd = est.expected_cost_usd = None
            est.notes.append("not in catalog snapshot")
        else:
            try:
                p = Pricing.from_catalog(entry)
                est.cost_usd = est.input_tokens * p.prompt + est.output_tokens * p.completion
                est.expected_cost_usd = est.input_tokens * p.prompt + expected_out * p.completion
            except ValueError as e:
                est.cost_usd = est.expected_cost_usd = None
                est.notes.append(str(e))

        out.append(est)
    basis = (f"measured usage from {next(iter(measured.values())).source_run} x{MEASURED_SAFETY_FACTOR} "
             "(models without measurements: full cap)") if measured else None
    return CostEstimate(out, snapshot_at, *( [basis] if basis else []))


def check_budget(estimate: CostEstimate, max_cost_usd: float) -> None:
    total = estimate.total_cost_usd
    if total is None:
        missing = [m.model_id for m in estimate.per_model if m.cost_usd is None]
        raise BudgetExceeded(f"cannot estimate cost for {missing}; refusing to run (run `santabench models sync`)")
    if total > max_cost_usd:
        raise BudgetExceeded(
            f"estimated cost ${total:.2f} exceeds budget ${max_cost_usd:.2f}; "
            "raise --max-cost-usd (or budget.max_cost_usd) explicitly to proceed")


class SpendTracker:
    """Hard cap on ACTUAL spend during a run (in addition to the preflight check)."""

    def __init__(self, max_cost_usd: float, already_spent: float = 0.0):
        self.max_cost_usd = max_cost_usd
        self.spent = already_spent

    def add(self, cost: float | None) -> None:
        if cost:
            self.spent += cost

    @property
    def exhausted(self) -> bool:
        return self.spent >= self.max_cost_usd


# Rough per-response latency assumptions (seconds) used only for the duration
# estimate before any data exists; `santabench status` uses measured latencies.
ASSUMED_LATENCY_S = {"plain": 8.0, "reasoning": 20.0}


def estimate_duration_s(plan: Plan, catalog: dict[str, dict], concurrency: int) -> float:
    specs = {m.id: m for m in plan.models}
    total = 0.0
    for t in plan.tasks:
        entry = catalog.get(t.model_id) or {}
        lat = ASSUMED_LATENCY_S["reasoning" if will_reason(entry, specs[t.model_id].reasoning_effort) else "plain"]
        total += lat * (2 if t.has_probe else 1)
    return total / max(1, concurrency)


def fmt_duration(seconds: float) -> str:
    m = int(round(seconds / 60))
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"
