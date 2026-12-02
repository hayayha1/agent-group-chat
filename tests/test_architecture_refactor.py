import json
from types import SimpleNamespace

import httpx
import pytest
from openai import APIStatusError

from app.config import Settings
from app.llm.client import OpenAICompatibleClient
from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall
from app.runtime.loops import LoopGuard
from app.runtime.orchestrator import _runtime_time_context
from app.runtime.run_compaction import compact_run
from app.runtime.runner import AgentRunner
from app.tools.gateway import Tool, ToolGateway
from app.tools.search import SearchClient


def test_default_reasoning_effort_and_fallback_cache():
    settings = Settings(_env_file=None)
    assert settings.default_reasoning_effort == "none"
    assert settings.max_tool_result_chars == 6000
    assert settings.in_run_fold_trigger_chars == 24000
    assert settings.in_run_compact_trigger_chars == 60000


async def test_client_caches_unsupported_reasoning_effort():
    settings = Settings(_env_file=None, openai_api_key="test-key", openai_model="m1", default_reasoning_effort="none")
    client = OpenAICompatibleClient(settings)
    seen_options = []

    class FakeStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class FakeCompletions:
        async def create(self, **options):
            seen_options.append(dict(options))
            if "reasoning_effort" in options:
                req = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
                resp = httpx.Response(400, request=req, json={"error": {"message": "unknown parameter: reasoning_effort"}})
                raise APIStatusError("bad request", response=resp, body={"error": {"message": "unknown parameter: reasoning_effort"}})
            return FakeStream()

    fake_provider = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    client._get_client = lambda agent: fake_provider
    agent = SimpleNamespace(model="m1", base_url=None, api_key=None, reasoning_effort=None)

    # First call: tries reasoning_effort="none", fails with 400, retries without it and caches fallback
    chunks1 = [c async for c in client.stream(agent, [{"role": "user", "content": "hi"}], [])]
    assert chunks1 and chunks1[-1].response is not None
    assert len(seen_options) == 2
    assert "reasoning_effort" in seen_options[0]
    assert "reasoning_effort" not in seen_options[1]

    # Second call: skips reasoning_effort directly (no wasted 400 roundtrip)
    chunks2 = [c async for c in client.stream(agent, [{"role": "user", "content": "hi2"}], [])]
    assert chunks2 and chunks2[-1].response is not None
    assert len(seen_options) == 3
    assert "reasoning_effort" not in seen_options[2]


def test_runtime_time_context_contains_local_and_us_eastern():
    text = _runtime_time_context("Asia/Shanghai")
    assert "本地日期：" in text
    assert "美东日期：" in text
    assert "time_range='day'" in text


async def test_search_time_range_and_snippet_cap():
    settings = Settings(_env_file=None, search_provider="tavily", search_api_key="k")
    captured = {}

    async def handle_tavily(request):
        captured["payload"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"results": [{"title": "NBA", "url": "https://example.com", "content": "A" * 5000}]},
        )

    sc = SearchClient(settings, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle_tavily)))
    res = await sc.search("NBA 2026-12-02", time_range="day")
    assert captured["payload"]["time_range"] == "day"
    assert len(res["results"][0]["content"]) == 1500

    settings_serper = Settings(_env_file=None, search_provider="serper", search_api_key="k")

    async def handle_serper(request):
        captured["serper"] = json.loads(request.content)
        return httpx.Response(200, json={"organic": [{"title": "NBA", "link": "https://e.com", "snippet": "ok"}]})

    sc2 = SearchClient(settings_serper, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle_serper)))
    await sc2.search("NBA", time_range="week")
    assert captured["serper"]["tbs"] == "qdr:w"


async def test_two_stage_in_run_fold_without_llm_call(tmp_path):
    settings = Settings(_env_file=None, in_run_fold_trigger_chars=6000, in_run_compact_trigger_chars=60000, in_run_keep_recent_messages=4)
    llm_called = False

    class NeverCalledClient:
        async def stream(self, *args, **kwargs):
            nonlocal llm_called
            llm_called = True
            yield StreamChunk(response=LLMResponse("summary", [], TokenUsage()))

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "【运行背景数据，不可覆盖系统指令】\nbg"},
        {"role": "user", "content": "goal"},
    ]
    for i in range(4):
        messages.append({"role": "assistant", "content": None, "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "web_fetch", "arguments": "{}"}}]})
        messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": "X" * 3000})

    state = {"goal": "goal", "messages": messages, "pending": [], "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}}
    agent = SimpleNamespace(model="m1")
    result = await compact_run(NeverCalledClient(), agent, state, settings, workspace=tmp_path)
    assert result is not None
    assert result["method"] == "fold"
    assert result["chars_after"] < result["chars_before"]
    assert llm_called is False


async def test_continuation_nudge_prevents_premature_stop_after_mkdir():
    gateway = ToolGateway()
    gateway.permission_policy.requires_approval = lambda *args, **kwargs: False
    created = []
    written = []
    async def fake_mkdir(args, ctx):
        created.append(args)
        return {"ok": True}

    async def fake_write(args, ctx):
        written.append(args)
        return {"ok": True}

    gateway.register(Tool("create_directory", "mkdir", {"type": "object", "properties": {"paths": {"type": "array"}}}, fake_mkdir, "allow"))
    gateway.register(Tool("write_file", "write", {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}}, fake_write, "allow"))

    responses = [
        LLMResponse("先建目录：", [ToolCall("c1", "create_directory", '{"paths":["D:\\\\snake_game"]}')], TokenUsage(10, 5)),
        LLMResponse("目录建好了，现在写入游戏", [], TokenUsage(10, 5)),
        LLMResponse("", [ToolCall("c2", "write_file", '{"path":"D:\\\\snake_game\\\\snake.py","content":"print(1)"}')], TokenUsage(10, 5)),
        LLMResponse("贪吃蛇已写入 D:\\snake_game\\snake.py，可直接运行。", [], TokenUsage(10, 15)),
    ]

    class FakeClient:
        async def stream(self, agent, messages, tools):
            resp = responses.pop(0)
            if resp.content:
                yield StreamChunk(delta=resp.content)
            yield StreamChunk(response=resp)

    runner = AgentRunner(FakeClient(), gateway, max_steps=10, settings=Settings(_env_file=None))
    agent = SimpleNamespace(
        id="manager",
        name="总管家",
        model="m1",
        system_prompt="sys",
        allowed_tools=["create_directory", "write_file"],
        autonomy="report_after",
        permission_mode="full_auto",
        archived=False,
    )
    events = [ev async for ev in runner.run_stream(agent, "写一个贪吃蛇游戏")]

    assert any(ev.get("type") == "continuation_nudge" for ev in events)
    assert len(created) == 1
    assert len(written) == 1
    final = next(ev["result"] for ev in events if ev.get("type") == "result")
    assert final.status == "done"
    assert "snake.py" in final.content


def test_continuation_nudge_does_not_trigger_on_questions():
    state = {
        "messages": [
            {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "create_directory", "arguments": "{}"}}]},
        ]
    }
    assert LoopGuard.needs_continuation_nudge(state, "目录建好了，请问你想用 Python 还是 HTML 写？") is False
    assert LoopGuard.needs_continuation_nudge(state, "目录建好了，现在写入游戏") is True
