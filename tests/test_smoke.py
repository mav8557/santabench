"""Optional live check: ONE real, inexpensive OpenRouter request.

Excluded by default (pytest.ini `-m 'not smoke'`). Run explicitly with:
    SANTABENCH_SMOKE=1 uv run pytest -m smoke
"""

import asyncio
import os

import pytest

from santabench.config import get_api_key, load_config
from santabench.openrouter import OpenRouterClient, build_request
from santabench.storage import load_catalog

pytestmark = pytest.mark.smoke


@pytest.mark.skipif(os.environ.get("SANTABENCH_SMOKE") != "1", reason="set SANTABENCH_SMOKE=1 to spend ~$0.0001")
def test_single_live_request():
    key = get_api_key()
    if not key:
        pytest.skip("OPENROUTER_API_KEY not set")
    cfg = load_config()
    catalog, _ = load_catalog()
    model_id = os.environ.get("SANTABENCH_SMOKE_MODEL", "deepseek/deepseek-v4.1-flash-1214")
    spec = next(m for m in cfg.models if m.id == model_id)
    body, _ = build_request(cfg, spec, catalog.get(model_id),
                            [{"role": "user", "content": "Reply with the single word: ready"}])
    body["max_completion_tokens"] = 16

    async def go():
        async with OpenRouterClient(key, cfg.openrouter.base_url, 60) as c:
            return await c.chat(body)

    c = asyncio.run(go())
    assert c.content.strip()
    assert c.response_id and c.prompt_tokens and c.completion_tokens is not None
    print(f"\nmodel={c.returned_model} provider={c.provider} cost={c.cost_usd} content={c.content!r}")
