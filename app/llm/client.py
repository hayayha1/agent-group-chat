import asyncio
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

    def provider(self, agent):
        key = agent.api_key or self.settings.openai_api_key
        if not key:
            raise ValueError("请先在模型设置中填写 API Key；本地兼容服务可填入 local。")
        return AsyncOpenAI(
            api_key=key,
            base_url=agent.base_url or self.settings.openai_base_url,
            timeout=self.settings.request_timeout,
            max_retries=0,
            http_client=httpx.AsyncClient(
                trust_env=self.settings.llm_trust_env,
                proxy=self.settings.llm_proxy,
                timeout=self.settings.request_timeout,
            ),
        )

    async def stream(self, agent, messages, tools):
        for attempt in range(self.settings.max_retries + 1):
            emitted = False
            try:
                async with self.pool.semaphore, self.provider(agent) as client:
                    options = dict(
                        model=agent.model or self.settings.openai_model,
                        messages=messages,
                        stream=True,
                        stream_options={"include_usage": True},
                    )
                    if tools:
                        options["tools"] = tools
                    if agent.reasoning_effort:
                        options["reasoning_effort"] = agent.reasoning_effort
                    try:
                        stream = await client.chat.completions.create(**options)
                    except APIStatusError as exc:
                        if (
                            "reasoning_effort" not in options
                            or exc.status_code != 400
                            or not any(
                                word in str(exc.body).lower()
                                for word in ("reasoning_effort", "unsupported", "unknown parameter")
                            )
                        ):
                            raise
                        options.pop("reasoning_effort")
                        logging.getLogger(__name__).warning(
                            "Provider rejected reasoning_effort; retrying without it"
                        )
                        stream = await client.chat.completions.create(**options)
                    content, calls, usage = "", {}, TokenUsage()
                    async with stream:
                        async for chunk in stream:
                            if chunk.usage:
                                usage = TokenUsage(chunk.usage.prompt_tokens, chunk.usage.completion_tokens)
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
