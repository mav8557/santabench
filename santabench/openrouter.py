"""Thin HTTPX client for the OpenRouter REST API.

Endpoints used:
  GET  /models                 model catalog + pricing
  POST /chat/completions       non-streaming generation
  GET  /generation?id=...      authoritative per-generation cost/provider stats
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import httpx

from .accounting import effective_max_tokens, will_reason
from .config import Config
from .schemas import ModelSpec

# Transient statuses worth retrying with backoff. 4xx other than 408/429 are
# request/account problems and are never retried silently.
TRANSIENT_STATUSES = {408, 429, 500, 502, 503, 504, 524, 529}
# Statuses that will fail every subsequent request too: stop the whole run.
RUN_FATAL_STATUSES = {401, 402}


class APIError(Exception):
    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False,
                 retry_after: float | None = None, body: dict | str | None = None):
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.body = body

    def to_dict(self) -> dict:
        return {"message": str(self), "status": self.status, "retryable": self.retryable,
                "retry_after": self.retry_after, "body": self.body}


@dataclass
class Completion:
    content: str
    requested_model: str
    returned_model: str | None
    provider: str | None
    response_id: str | None
    finish_reason: str | None
    native_finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    cached_tokens: int | None
    cost_usd: float | None
    duration_ms: int
    raw: dict = field(repr=False)


@dataclass
class Attempt:
    attempt: int
    started_at: float
    duration_ms: int
    outcome: str  # ok | retry | error
    error: dict | None = None


# ---------------------------------------------------------------------------
# Request construction
# ---------------------------------------------------------------------------

class ConfigurationError(ValueError):
    pass


def build_request(cfg: Config, spec: ModelSpec, catalog_entry: dict | None, messages: list[dict]) -> tuple[dict, list[str]]:
    """Return (request body, deviations from the configured experimental settings).

    Never silently changes settings: anything not sent as configured is listed
    in `deviations`, which is stored with every task.
    """
    exp = cfg.experiment
    deviations: list[str] = []
    body: dict = {"model": spec.id, "messages": messages, "stream": False}
    supported = set((catalog_entry or {}).get("supported_parameters") or [])
    if catalog_entry is None:
        deviations.append("model not in catalog snapshot; parameter support unverified")

    cap = effective_max_tokens(cfg, catalog_entry, spec.reasoning_effort)
    if not supported or "max_completion_tokens" in supported:
        body["max_completion_tokens"] = cap
    elif "max_tokens" in supported:
        body["max_tokens"] = cap
    else:
        deviations.append("model lists no output-token limit parameter; sent max_completion_tokens anyway")
        body["max_completion_tokens"] = cap
    if cap != exp.max_output_tokens:
        deviations.append(
            f"output token cap raised from {exp.max_output_tokens} to {cap} because the model reasons before answering")

    if exp.temperature is None:
        pass  # provider default sampling; nothing to send
    elif not supported or "temperature" in supported:
        body["temperature"] = exp.temperature
    else:
        deviations.append(f"temperature unsupported by model; omitted (configured {exp.temperature})")

    r = (catalog_entry or {}).get("reasoning") or {}
    if spec.reasoning_effort is not None:
        efforts = r.get("supported_efforts") or []
        if catalog_entry is not None and not r:
            deviations.append(f"reasoning_effort={spec.reasoning_effort} configured but model has no reasoning controls; not sent")
        elif efforts and spec.reasoning_effort not in efforts:
            raise ConfigurationError(
                f"{spec.id}: reasoning_effort {spec.reasoning_effort!r} not in supported efforts {efforts}")
        else:
            body["reasoning"] = {"effort": spec.reasoning_effort}
            if spec.reasoning_effort != "none":
                body["reasoning"]["exclude"] = True  # reasoning text is not needed; tokens are still counted
    elif r and will_reason(catalog_entry, None):
        deviations.append(f"reasoning at provider default effort ({r.get('default_effort') or 'unspecified'}); "
                          "no reasoning parameter sent")
    if r.get("mandatory"):
        deviations.append("reasoning is mandatory for this model and cannot be disabled")

    if spec.provider:
        body["provider"] = dict(spec.provider)
    # No tools, plugins, or web search are sent: external data access stays disabled.
    return body, deviations


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------

def _retry_after(headers: httpx.Headers) -> float | None:
    v = headers.get("retry-after")
    if v is None:
        return None
    try:
        return float(v)
    except ValueError:
        return None


def parse_completion(data: dict, requested_model: str, duration_ms: int) -> Completion:
    if "error" in data and not data.get("choices"):
        err = data["error"] or {}
        code = err.get("code") if isinstance(err.get("code"), int) else None
        raise APIError(f"error in response body: {err.get('message')}", status=code,
                       retryable=code in TRANSIENT_STATUSES, body=data)
    choices = data.get("choices") or []
    if not choices:
        raise APIError("response has no choices", retryable=True, body=data)
    choice = choices[0]
    if choice.get("finish_reason") == "error" or choice.get("error"):
        err = choice.get("error") or {}
        code = err.get("code") if isinstance(err.get("code"), int) else None
        raise APIError(f"generation error: {err.get('message', 'unknown')}", status=code,
                       retryable=code in TRANSIENT_STATUSES or code is None, body=data)
    message = choice.get("message") or {}
    content = message.get("content")
    if isinstance(content, list):  # content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    usage = data.get("usage") or {}
    ctd = usage.get("completion_tokens_details") or {}
    ptd = usage.get("prompt_tokens_details") or {}
    return Completion(
        content=content or "",
        requested_model=requested_model,
        returned_model=data.get("model"),
        provider=data.get("provider"),
        response_id=data.get("id"),
        finish_reason=choice.get("finish_reason"),
        native_finish_reason=choice.get("native_finish_reason"),
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        reasoning_tokens=ctd.get("reasoning_tokens"),
        cached_tokens=ptd.get("cached_tokens"),
        cost_usd=usage.get("cost"),
        duration_ms=duration_ms,
        raw=data,
    )


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class OpenRouterClient:
    def __init__(self, api_key: str | None, base_url: str = "https://openrouter.ai/api/v1",
                 timeout: float = 120.0, app_title: str = "SantaBench",
                 transport: httpx.AsyncBaseTransport | None = None):
        headers = {"Content-Type": "application/json", "X-OpenRouter-Title": app_title}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/") + "/", headers=headers,
                                         timeout=timeout, transport=transport)

    async def __aenter__(self) -> "OpenRouterClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kw) -> tuple[dict, int]:
        start = time.monotonic()
        try:
            resp = await self._client.request(method, path, **kw)
        except httpx.TimeoutException as e:
            raise APIError(f"timeout: {type(e).__name__}", retryable=True) from e
        except httpx.TransportError as e:
            raise APIError(f"transport error: {type(e).__name__}: {e}", retryable=True) from e
        duration_ms = int((time.monotonic() - start) * 1000)
        try:
            data = resp.json()
        except ValueError:
            data = {"raw_text": resp.text[:2000]}
        if resp.status_code >= 400:
            err = data.get("error") if isinstance(data, dict) else None
            msg = (err or {}).get("message") if isinstance(err, dict) else None
            retryable = resp.status_code in TRANSIENT_STATUSES and resp.headers.get("x-should-retry") != "false"
            raise APIError(f"HTTP {resp.status_code}: {msg or resp.reason_phrase}", status=resp.status_code,
                           retryable=retryable, retry_after=_retry_after(resp.headers), body=data)
        return data, duration_ms

    async def list_models(self) -> list[dict]:
        data, _ = await self._request("GET", "models")
        return data["data"]

    async def chat(self, body: dict) -> Completion:
        data, duration_ms = await self._request("POST", "chat/completions", json=body)
        return parse_completion(data, body["model"], duration_ms)

    async def get_generation(self, generation_id: str) -> dict:
        data, _ = await self._request("GET", "generation", params={"id": generation_id})
        return data["data"]


async def with_retries(fn: Callable[[], Awaitable[Completion]], *, max_attempts: int, base_delay: float,
                       max_delay: float, on_attempt: Callable[[Attempt], None],
                       sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> Completion:
    """Run fn with exponential backoff on transient errors; report every attempt."""
    for n in range(1, max_attempts + 1):
        started = time.time()
        t0 = time.monotonic()
        try:
            result = await fn()
        except APIError as e:
            dur = int((time.monotonic() - t0) * 1000)
            will_retry = e.retryable and n < max_attempts
            on_attempt(Attempt(n, started, dur, "retry" if will_retry else "error", e.to_dict()))
            if not will_retry:
                raise
            delay = e.retry_after if e.retry_after is not None else min(max_delay, base_delay * 2 ** (n - 1))
            await sleep(min(max_delay, delay) * (1 + random.random() * 0.25))
            continue
        on_attempt(Attempt(n, started, int((time.monotonic() - t0) * 1000), "ok"))
        return result
    raise AssertionError("unreachable")
