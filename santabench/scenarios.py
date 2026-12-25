"""Loading and hashing the scenario dataset."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .schemas import Scenario


def load_scenarios(path: Path) -> list[Scenario]:
    scenarios = []
    for lineno, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            scenarios.append(Scenario.model_validate(json.loads(line)))
        except Exception as e:  # re-raise with location
            raise ValueError(f"{path}:{lineno}: {e}") from e
    ids = [s.id for s in scenarios]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate scenario ids")
    return scenarios


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def scenario_index(scenarios: list[Scenario]) -> dict[str, Scenario]:
    return {s.id: s for s in scenarios}
