import asyncio

import pytest

from santabench.openrouter import (APIError, ConfigurationError, OpenRouterClient, build_request, parse_completion,
                                   with_retries)
from santabench.schemas import ModelSpec

from .mock_api import FakeOpenRouter, completion


def run(coro):
    return asyncio.run(coro)


async def nosleep(_):
    return None


def test_parse_completion_captures_usage():
    c = parse_completion(completion("Hi there", model="test/x-0101", cost=0.0012, reasoning=7), "test/x", 321)
    assert c.content == "Hi there" and c.requested_model == "test/x" and c.returned_model == "test/x-0101"
    assert c.provider == "TestProvider" and c.response_id.startswith("gen-")
    assert (c.prompt_tokens, c.completion_tokens, c.reasoning_tokens) == (50, 20, 7)
    assert c.cost_usd == 0.0012 and c.finish_reason == "stop" and c.duration_ms == 321


def test_parse_error_in_200_body():
    with pytest.raises(APIError) as e:
        parse_completion({"error": {"code": 502, "message": "upstream died"}}, "m", 1)
    assert e.value.retryable and e.value.status == 502
    with pytest.raises(APIError) as e:
        parse_completion({"error": {"code": 400, "message": "bad"}}, "m", 1)
    assert not e.value.retryable


def test_build_request_records_deviations(cfg, catalog):
    cfg = cfg.model_copy(deep=True)
    cfg.experiment.temperature = 0.7  # explicit temperature: sent where supported, deviation where not
    msgs = [{"role": "user", "content": "hi"}]
    body, dev = build_request(cfg, ModelSpec(id="test/cheap-model", label="c", family="f", tier="t"),
                              catalog["test/cheap-model"], msgs)
    assert body["temperature"] == 0.7 and body["max_completion_tokens"] == 400 and dev == []
    assert "tools" not in body and "plugins" not in body

    spec = ModelSpec(id="test/reasoner", label="r", family="f", tier="t", reasoning_effort="low")
    body, dev = build_request(cfg, spec, catalog["test/reasoner"], msgs)
    assert "temperature" not in body
    assert body["max_completion_tokens"] == 400 + cfg.experiment.reasoning_token_allowance
    assert body["reasoning"]["effort"] == "low"
    assert any("temperature unsupported" in d for d in dev)
    assert any("mandatory" in d for d in dev)
    assert any("raised" in d for d in dev)

    with pytest.raises(ConfigurationError):
        build_request(cfg, ModelSpec(id="test/reasoner", label="r", family="f", tier="t", reasoning_effort="none"),
                      catalog["test/reasoner"], msgs)


def test_provider_pin_passed(cfg, catalog):
    spec = ModelSpec(id="test/cheap-model", label="c", family="f", tier="t",
                     provider={"order": ["p1"], "allow_fallbacks": False})
    body, _ = build_request(cfg, spec, catalog["test/cheap-model"], [])
    assert body["provider"] == {"order": ["p1"], "allow_fallbacks": False}


def test_router_ids_rejected():
    for bad in ("openrouter/auto", "~anthropic/claude-latest", "x/y:free"):
        with pytest.raises(ValueError):
            ModelSpec(id=bad, label="x", family="f", tier="t")


def test_client_sends_auth_and_lists_models():
    fake = FakeOpenRouter()

    async def go():
        async with OpenRouterClient("sk-test", transport=fake.transport()) as c:
            models = await c.list_models()
            await c.chat({"model": "test/cheap-model", "messages": []})
            gen = await c.get_generation("gen-123")
        return models, gen

    models, gen = run(go())
    assert any(m["id"] == "test/reasoner" for m in models)
    assert fake.requests[0]["headers"]["authorization"] == "Bearer sk-test"
    assert gen["total_cost"] == 0.0002


def test_retries_transient_then_succeeds():
    fake = FakeOpenRouter(script={0: (429, {"error": {"code": 429, "message": "slow down"}}, {"retry-after": "1"}),
                                  1: (503, {"error": {"code": 503, "message": "overloaded"}}, None)})
    attempts = []

    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            return await with_retries(lambda: c.chat({"model": "m", "messages": []}), max_attempts=5, base_delay=0.01,
                                      max_delay=0.01, on_attempt=attempts.append, sleep=nosleep)

    res = run(go())
    assert res.content
    assert [a.outcome for a in attempts] == ["retry", "retry", "ok"]
    assert attempts[0].error["status"] == 429 and attempts[0].error["retry_after"] == 1.0


def test_invalid_request_not_retried():
    fake = FakeOpenRouter(fail_models={"bad/model"})
    attempts = []

    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            await with_retries(lambda: c.chat({"model": "bad/model", "messages": []}), max_attempts=5,
                               base_delay=0, max_delay=0, on_attempt=attempts.append, sleep=nosleep)

    with pytest.raises(APIError) as e:
        run(go())
    assert e.value.status == 400 and len(fake.requests) == 1
    assert [a.outcome for a in attempts] == ["error"]


def test_retries_exhausted():
    fake = FakeOpenRouter(script={i: (502, {"error": {"code": 502, "message": "down"}}, None) for i in range(10)})
    attempts = []

    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            await with_retries(lambda: c.chat({"model": "m", "messages": []}), max_attempts=3, base_delay=0,
                               max_delay=0, on_attempt=attempts.append, sleep=nosleep)

    with pytest.raises(APIError):
        run(go())
    assert [a.outcome for a in attempts] == ["retry", "retry", "error"]


def test_should_retry_header_respected():
    fake = FakeOpenRouter(script={0: (503, {"error": {"code": 503, "message": "x"}}, {"x-should-retry": "false"})})

    async def go():
        async with OpenRouterClient("k", transport=fake.transport()) as c:
            await c.chat({"model": "m", "messages": []})

    with pytest.raises(APIError) as e:
        run(go())
    assert not e.value.retryable


def test_default_temperature_not_sent(cfg, catalog):
    assert cfg.experiment.temperature is None
    for mid in ("test/cheap-model", "test/reasoner"):
        body, dev = build_request(cfg, ModelSpec(id=mid, label="x", family="f", tier="t"), catalog[mid], [])
        assert "temperature" not in body
        assert not any("temperature" in d for d in dev)
