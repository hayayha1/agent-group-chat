import json

import httpx
from openai import AsyncOpenAI

from app.llm.client import OpenAICompatibleClient


async def test_provider_ignores_inherited_proxy_by_default(settings, agent, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    settings.openai_api_key = "test-not-a-real-key"
    async with OpenAICompatibleClient(settings).provider(agent) as provider:
        assert provider._client._trust_env is False
        assert not provider._client._mounts


async def test_provider_accepts_explicit_proxy(settings, agent):
    settings.openai_api_key = "test-not-a-real-key"
    settings.llm_proxy = "http://127.0.0.1:7890"
    async with OpenAICompatibleClient(settings).provider(agent) as provider:
        assert provider._client._mounts


async def test_sdk_stream_assembly_and_retry(settings, agent, monkeypatch):
    settings.max_retries = 1
    client = OpenAICompatibleClient(settings)
    attempts = 0

    async def handle(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, json={"error": {"message": "rate limit"}})
        payload = json.loads(request.content)
        assert payload["model"] == settings.openai_model
        chunks = [
            {"choices": [{"index": 0, "delta": {"content": "计划"}}]},
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "c1",
                                    "type": "function",
                                    "function": {"name": "echo", "arguments": '{"x":'},
                                }
                            ]
                        },
                    }
                ]
            },
            {
                "choices": [
                    {"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]}}
                ]
            },
            {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
        ]
        body = (
            "".join(
                "data: "
                + json.dumps(
                    {"id": "chat1", "object": "chat.completion.chunk", "created": 1, "model": "mock", **chunk}
                )
                + "\n\n"
                for chunk in chunks
            )
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    def provider(_):
        return AsyncOpenAI(
            api_key="test",
            base_url="https://provider.invalid/v1",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        )

    async def no_sleep(_):
        pass

    monkeypatch.setattr(client, "provider", provider)
    monkeypatch.setattr("app.llm.client.asyncio.sleep", no_sleep)
    events = [event async for event in client.stream(agent, [{"role": "user", "content": "任务"}], [])]
    assert attempts == 2
    assert events[0].delta == "计划"
    response = events[-1].response
    assert response.tool_calls[0].arguments == '{"x":1}'
    assert response.usage.prompt_tokens == 10
