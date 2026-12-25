import pytest

from santabench.config import load_config
from santabench.scenarios import load_scenarios
from santabench.variants import render_all


@pytest.fixture(scope="session")
def cfg():
    return load_config()


@pytest.fixture(scope="session")
def scenarios(cfg):
    return load_scenarios(cfg.dataset_path())


@pytest.fixture(scope="session")
def variants(cfg, scenarios):
    return render_all(scenarios, cfg.experiment.enabled_conditions, cfg.system_prompt, cfg.recall_probe)


import json
from pathlib import Path

from santabench.schemas import ModelSpec

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def catalog():
    data = json.loads((FIXTURES / "catalog.json").read_text())["data"]
    return {m["id"]: m for m in data}


@pytest.fixture
def test_models():
    return [
        ModelSpec(id="test/cheap-model", label="CheapLabel", family="fam-alpha", tier="economy"),
        ModelSpec(id="test/reasoner", label="ReasonerLabel", family="fam-beta", tier="frontier", reasoning_effort="low"),
    ]


@pytest.fixture
def ten_models():
    return [ModelSpec(id=f"fam{i % 5}/model-{i}", label=f"M{i}", family=f"fam{i % 5}", tier="t") for i in range(10)]
