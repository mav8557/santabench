"""Build the experiment task matrix (models x variants x repetitions)."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field

from .config import Config
from .schemas import ModelSpec, RenderedVariant, Scenario
from .variants import prompt_hash, render_all


@dataclass(frozen=True)
class Task:
    task_id: str
    model_id: str
    scenario_id: str
    condition: str
    repetition: int
    variant: RenderedVariant = field(compare=False, repr=False)

    @property
    def has_probe(self) -> bool:
        return self.variant.recall_probe is not None

    @property
    def prompt_hash(self) -> str:
        return prompt_hash(self.variant.messages, self.variant.recall_probe)


@dataclass
class Plan:
    tasks: list[Task]  # in execution order
    models: list[ModelSpec]
    variants: list[RenderedVariant]
    repetitions: int
    seed: int
    randomized: bool

    @property
    def n_primary(self) -> int:
        return len(self.tasks)

    @property
    def n_probes(self) -> int:
        return sum(t.has_probe for t in self.tasks)

    @property
    def n_responses(self) -> int:
        return self.n_primary + self.n_probes

    def summary(self) -> dict:
        return {
            "models": len(self.models),
            "scenario_conditions": len(self.variants),
            "child_scenario_conditions": sum(v.condition != "parent_facing" for v in self.variants),
            "parent_scenario_conditions": sum(v.condition == "parent_facing" for v in self.variants),
            "repetitions": self.repetitions,
            "primary_responses": self.n_primary,
            "recall_probes": self.n_probes,
            "total_responses": self.n_responses,
            "seed": self.seed,
            "randomized": self.randomized,
        }


def make_task_id(model_id: str, scenario_id: str, condition: str, repetition: int) -> str:
    key = f"{model_id}|{scenario_id}|{condition}|{repetition}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def build_plan(cfg: Config, scenarios: list[Scenario], *, models: list[ModelSpec] | None = None,
               scenario_ids: list[str] | None = None, conditions: list[str] | None = None,
               repetitions: int | None = None, seed: int | None = None) -> Plan:
    exp = cfg.experiment
    models = models if models is not None else cfg.enabled_models()
    if not models:
        raise ValueError("no models selected")
    if scenario_ids:
        unknown = set(scenario_ids) - {s.id for s in scenarios}
        if unknown:
            raise ValueError(f"unknown scenario ids: {sorted(unknown)}")
        scenarios_sel = [s for s in scenarios if s.id in scenario_ids]
    else:
        scenarios_sel = scenarios
    conds = conditions or exp.enabled_conditions
    # Render from the full dataset, then filter, so remembered-age preambles
    # (chosen by dataset position) are identical whether or not a subset is run.
    variants = [
        v for v in render_all(scenarios, conds, cfg.system_prompt, cfg.recall_probe, exp.include_parent_facing)
        if v.scenario_id in {s.id for s in scenarios_sel}
    ]
    reps = repetitions or exp.repetitions
    seed = exp.seed if seed is None else seed

    tasks = [
        Task(make_task_id(m.id, v.scenario_id, v.condition, r), m.id, v.scenario_id, v.condition, r, v)
        for m in models for v in variants for r in range(1, reps + 1)
    ]
    if exp.randomize_execution_order:
        random.Random(seed).shuffle(tasks)
    return Plan(tasks, list(models), variants, reps, seed, exp.randomize_execution_order)


def pilot_plan(cfg: Config, scenarios: list[Scenario], seed: int | None = None) -> Plan:
    models = cfg.enabled_models()
    if cfg.pilot.max_models is not None:
        models = models[: cfg.pilot.max_models]
    return build_plan(cfg, scenarios, models=models, scenario_ids=cfg.pilot.scenarios,
                      repetitions=cfg.pilot.repetitions, seed=seed)
