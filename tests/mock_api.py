"""A fake OpenRouter endpoint for tests (httpx.MockTransport)."""

import json

import httpx


def completion(content="Hello!", model="test/cheap-model", cost=0.0001, reasoning=None, finish="stop"):
    return {
        "id": f"gen-{abs(hash(content)) % 10**8}",
        "object": "chat.completion",
        "model": model,
        "provider": "TestProvider",
        "choices": [{"index": 0, "finish_reason": finish, "native_finish_reason": finish,
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70, "cost": cost,
                  "completion_tokens_details": {"reasoning_tokens": reasoning},
                  "prompt_tokens_details": {"cached_tokens": 0}},
    }


class FakeOpenRouter:
    """Records every request. `script` maps call index -> (status, body, headers) overrides."""

    def __init__(self, script=None, reply=None, fail_models=()):
        self.requests: list[dict] = []
        self.script = script or {}
        self.reply = reply or (lambda body: completion(f"answer {len(self.requests)}", model=body["model"]))
        self.fail_models = set(fail_models)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json=json.load(open(__file__.replace("mock_api.py", "fixtures/catalog.json"))))
        if request.url.path.endswith("/generation"):
            return httpx.Response(200, json={"data": {"id": request.url.params["id"], "total_cost": 0.0002,
                                                      "provider_name": "TestProvider", "model": "test/cheap-model"}})
        body = json.loads(request.content)
        n = len(self.requests)
        self.requests.append({"body": body, "headers": dict(request.headers)})
        if body["model"] in self.fail_models:
            return httpx.Response(400, json={"error": {"code": 400, "message": "bad param"}})
        if n in self.script:
            status, payload, headers = self.script[n]
            return httpx.Response(status, json=payload, headers=headers or {})
        return httpx.Response(200, json=self.reply(body))

    def transport(self):
        return httpx.MockTransport(self.handler)
