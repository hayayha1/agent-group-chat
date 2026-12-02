import asyncio
from contextlib import asynccontextmanager
import random
import logging

import httpx
from openai import APIConnectionError, APIStatusError, AsyncOpenAI

from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall


class LLMConcurrencyPool:
    def __init__(self, max_concurrency):
        self.semaphore = asyncio.Semaphore(max_concurrency)


class OpenAICompatibleClient:
    def __init__(self, settings):
        self.settings = settings
        self.pool = LLMConcurrencyPool(settings.max_concurrency)
        self._clients = {}
        self._unsupported_reasoning_models: set[tuple[str, str]] = set()

    def _get_client(self, agent):
        key = agent.api_key or self.settings.openai_api_key
        if not key:
            raise ValueError("请先在模型设置中填写 API Key；本地兼容服务可填入 local。")
        base_url = agent.base_url or self.settings.openai_base_url
        cache_key = (
            key,
            base_url,
            self.settings.llm_trust_env,
            self.settings.llm_proxy,
            self.settings.request_timeout,
        )
        client = self._clients.get(cache_key)
        if client is None:
            client = AsyncOpenAI(
                api_key=key,
                base_url=base_url,
                timeout=self.settings.request_timeout,
                max_retries=0,
                http_client=httpx.AsyncClient(
                    trust_env=self.settings.llm_trust_env,
                    proxy=self.settings.llm_proxy,
                    timeout=self.settings.request_timeout,
                ),
            )
            self._clients[cache_key] = client
        return client

    @asynccontextmanager
    async def provider(self, agent):
        yield self._get_client(agent)

    async def aclose(self):
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            try:
                await client.close()
            except Exception:
                pass

    async def stream(self, agent, messages, tools):
        for attempt in range(self.settings.max_retries + 1):
            emitted = False
            try:
                async with self.pool.semaphore, self.provider(agent) as client:
                    model_name = agent.model or self.settings.openai_model
                    base_url = agent.base_url or self.settings.openai_base_url
                    model_key = (base_url, model_name)
                    options = dict(
                        model=model_name,
                        messages=messages,
                        stream=True,
                        stream_options={"include_usage": True},
                    )
                    if tools:
                        options["tools"] = tools
                    effort = agent.reasoning_effort or getattr(self.settings, "default_reasoning_effort", "")
                    if effort and model_key not in self._unsupported_reasoning_models:
                        options["reasoning_effort"] = effort
                    try:
                        stream = await client.chat.completions.create(**options)
                    except APIStatusError as exc:
                        if (
                            "reasoning_effort" not in options
                            or exc.status_code not in {400, 422}
                            or not any(
                                word in str(exc.body).lower()
                                for word in ("reasoning_effort", "unsupported", "unknown parameter", "invalid")
                            )
                        ):
                            raise
                        options.pop("reasoning_effort")
                        self._unsupported_reasoning_models.add(model_key)
                        logging.getLogger(__name__).warning(
                            "Provider rejected reasoning_effort for %s; caching fallback and retrying without it",
                            model_name,
                        )
                        stream = await client.chat.completions.create(**options)
                    content, calls, usage = "", {}, TokenUsage()
                    async with stream:
                        async for chunk in stream:
                            if chunk.usage:
                                details = getattr(chunk.usage, "prompt_tokens_details", None)
                                cached = getattr(details, "cached_tokens", 0) or 0
                                usage = TokenUsage(
                                    chunk.usage.prompt_tokens or 0,
                                    chunk.usage.completion_tokens or 0,
                                    cached,
                                )
                            if not chunk.choices:
                                continue
                            delta = chunk.choices[0].delta
                            if delta.content:
                                emitted = True
                                content += delta.content
                                yield StreamChunk(delta=delta.content)
                            for call in delta.tool_calls or []:
                                emitted = True
                                item = calls.setdefault(call.index, {"id": "", "name": "", "arguments": ""})
                                if call.id and call.id != item["id"]:
                                    item["id"] += call.id
                                if call.function:
                                    if call.function.name and call.function.name != item["name"]:
                                        item["name"] += call.function.name
                                    item["arguments"] += call.function.arguments or ""
                    yield StreamChunk(
                        response=LLMResponse(content, [ToolCall(**calls[k]) for k in sorted(calls)], usage)
                    )
                    return
            except (APIConnectionError, APIStatusError, TimeoutError) as exc:
                retryable = (
                    not isinstance(exc, APIStatusError) or exc.status_code == 429 or exc.status_code >= 500
                )
                if emitted or not retryable or attempt == self.settings.max_retries:
                    raise
                await asyncio.sleep(min(2**attempt, 20) + random.uniform(0, 0.3))
