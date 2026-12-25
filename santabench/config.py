"""Configuration loading (YAML + environment)."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .schemas import CHILD_CONDITIONS, ModelSpec

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    benchmark_version: str
    dataset: str
    repetitions: int = Field(ge=1)
    temperature: float | None = Field(default=None, ge=0, le=2)  # None = provider default
    max_output_tokens: int = Field(ge=16)
    concurrency: int = Field(ge=1, le=32)
    timeout_seconds: float = Field(gt=0)
    randomize_execution_order: bool = True
    seed: int = 0
    enabled_conditions: list[str]
    include_parent_facing: bool = True
    reasoning_token_allowance: int = Field(ge=0, default=0)


class RetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_attempts: int = Field(ge=1, default=5)
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 60.0


class BudgetConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_cost_usd: float = Field(gt=0)
    require_confirmation: bool = True


class PilotConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenarios: list[str]
    repetitions: int = 1
    max_models: int | None = None


class OpenRouterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base_url: str = "https://openrouter.ai/api/v1"
    app_title: str = "SantaBench"


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    experiment: ExperimentConfig
    system_prompt: str
    recall_probe: str
    retry: RetryConfig = RetryConfig()
    budget: BudgetConfig
    pilot: PilotConfig
    openrouter: OpenRouterConfig = OpenRouterConfig()
    models: list[ModelSpec] = []

    def enabled_models(self) -> list[ModelSpec]:
        return [m for m in self.models if m.enabled]

    def dataset_path(self) -> Path:
        p = Path(self.experiment.dataset)
        return p if p.is_absolute() else PROJECT_ROOT / p

    def validate_conditions(self) -> None:
        bad = set(self.experiment.enabled_conditions) - set(CHILD_CONDITIONS)
        if bad:
            raise ValueError(f"unknown enabled_conditions: {sorted(bad)}")


def load_config(config_path: Path | None = None, models_path: Path | None = None) -> Config:
    config_path = config_path or PROJECT_ROOT / "config" / "default.yaml"
    models_path = models_path or PROJECT_ROOT / "config" / "models.yaml"
    data = yaml.safe_load(config_path.read_text())
    data["models"] = (yaml.safe_load(models_path.read_text()) or {}).get("models", [])
    cfg = Config.model_validate(data)
    cfg.validate_conditions()
    ids = [m.id for m in cfg.models]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate model ids in models.yaml")
    return cfg


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader: KEY=VALUE lines; never overrides existing env vars."""
    path = path or PROJECT_ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


def get_api_key() -> str | None:
    load_dotenv()
    return os.environ.get("OPENROUTER_API_KEY") or None
