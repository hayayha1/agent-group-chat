import asyncio
import json

from app.config import Settings
from app.db.models import Agent
from app.llm.client import OpenAICompatibleClient
from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall
from app.runtime.runner import AgentRunner
from app.tools.builtin import Builtins
from app.tools.gateway import Tool, ToolGateway


class SequenceLLM:
    def __init__(self, responses, on_turn=None):
        self.responses = list(responses)
        self.on_turn = on_turn
        self.calls = []

    async def stream(self, agent, messages, tools):
        self.calls.append(messages)
        idx = len(self.calls) - 1
        if self.on_turn:
            self.on_turn(idx)
        resp = self.responses[idx]
        if resp.content:
            yield StreamChunk(delta=resp.content)
        yield StreamChunk(response=resp)


async def test_runner_executes_readonly_tool_batch_concurrently():
    active = 0
    peak = 0

    async def fake_read(args, _ctx):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return {"path": args["path"], "ok": True}

    gateway = ToolGateway()
    gateway.register(
        Tool(
            "read_file",
            "read",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            fake_read,
            "allow",
        )
    )
    agent = Agent(id="researcher", name="研究员", role="r", system_prompt="sys", allowed_tools=["read_file"])
    llm = SequenceLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall("c1", "read_file", json.dumps({"path": "a.txt"})),
                    ToolCall("c2", "read_file", json.dumps({"path": "b.txt"})),
                    ToolCall("c3", "read_file", json.dumps({"path": "c.txt"})),
                ],
                usage=TokenUsage(10, 5),
            ),
            LLMResponse(content="全部读取完成", usage=TokenUsage(10, 5)),
        ]
    )
    runner = AgentRunner(llm, gateway)
    results = []
    async for ev in runner.run_stream(agent, "读三个文件"):
        if ev["type"] == "tool_result":
            results.append(ev["result"]["path"])
        elif ev["type"] == "result":
            assert ev["result"].status == "done"

    assert peak >= 2
    assert results == ["a.txt", "b.txt", "c.txt"]


async def test_runner_catches_late_steering_before_done():
    pending_notes = []

    def on_turn(idx):
        if idx == 0:
            # Simulate user sending a steering note while the final answer is streaming.
            pending_notes.append("做完之后再做一个总结表格")

    gateway = ToolGateway()
    agent = Agent(id="researcher", name="研究员", role="r", system_prompt="sys", allowed_tools=[])
    llm = SequenceLLM(
        [
            LLMResponse(content="初版报告完成", usage=TokenUsage(10, 5)),
            LLMResponse(content="已补充总结表格", usage=TokenUsage(10, 5)),
        ],
        on_turn=on_turn,
    )
    runner = AgentRunner(llm, gateway)
    final = None
    async for ev in runner.run_stream(
        agent,
        "写报告",
        context={"consume_steering": lambda: [pending_notes.pop(0)] if pending_notes else []},
    ):
        if ev["type"] == "result":
            final = ev["result"]

    assert final is not None and final.status == "done"
    assert final.content == "已补充总结表格"
    assert len(llm.calls) == 2
    assert any("做完之后再做一个总结表格" in str(m.get("content", "")) for m in llm.calls[1])


async def test_openai_client_reuses_pooled_provider_and_closes():
    settings = Settings(openai_api_key="test-key", openai_base_url="https://api.example.com/v1")
    client = OpenAICompatibleClient(settings)
    agent = Agent(id="researcher", name="研究员", role="r", system_prompt="sys", allowed_tools=[])
    async with client.provider(agent) as first:
        pass
    async with client.provider(agent) as second:
        pass
    assert first is second
    await client.aclose()
    assert len(client._clients) == 0


def test_clean_html_strips_scripts_and_preserves_rss():
    html = (
        "<!doctype html><html><head><style>.a{color:red}</style>"
        "<script>alert(1)</script></head><body><h1>标题</h1><p>正文内容</p></body></html>"
    )
    cleaned = Builtins.clean_html(html, "text/html; charset=utf-8")
    assert "alert(1)" not in cleaned
    assert ".a{color:red}" not in cleaned
    assert "标题" in cleaned and "正文内容" in cleaned

    rss = '<?xml version="1.0"?><rss><channel><item><title>AI News</title></item></channel></rss>'
    assert Builtins.clean_html(rss, "application/xml") == rss


async def test_compact_run_skips_llm_summary_when_middle_is_already_compact(tmp_path):
    from app.runtime.run_compaction import compact_run

    class NoCallLLM:
        async def stream(self, agent, messages, tools):
            raise AssertionError("LLM summarizer should not be called when middle is small")
            yield  # pragma: no cover

    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'c.db'}",
        workspace_dir=tmp_path / "ws",
        in_run_compact_trigger_chars=20000,
        in_run_keep_recent_messages=4,
    )
    agent = Agent(id="researcher", name="研究员", role="r", system_prompt="sys", allowed_tools=[])
    state = {
        "goal": "调研",
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "调研"},
            {"role": "assistant", "content": "a1"},
            {"role": "tool", "tool_call_id": "t1", "content": "x" * 6000},
            {"role": "assistant", "content": "a2"},
            {"role": "tool", "tool_call_id": "t2", "content": "y" * 20000},
            {"role": "assistant", "content": "a3"},
            {"role": "tool", "tool_call_id": "t3", "content": "z" * 1000},
        ],
    }
    event = await compact_run(NoCallLLM(), agent, state, settings, tmp_path / "ws")
    assert event is not None
    assert event["method"] == "fold"


async def test_loop_guard_file_churn_search_churn_and_final_step_wrap_up():
    from app.runtime.loops import LoopGuard

    # 1. File churn warning triggers once per path at threshold=5
    state = {
        "messages": [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": f"e{i}", "function": {"name": "str_replace", "arguments": json.dumps({"path": "doc.md"})}}
                    for i in range(5)
                ],
            }
        ]
    }
    assert LoopGuard.file_edit_warning(state) == ("doc.md", 5)
    assert LoopGuard.file_edit_warning(state) is None

    # 2. Search churn warning triggers once at threshold=8
    search_state = {
        "messages": [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": f"s{i}", "function": {"name": "web_search", "arguments": json.dumps({"query": f"q{i}"})}}
                    for i in range(8)
                ],
            }
        ]
    }
    assert LoopGuard.search_churn_warning(search_state) == 8
    assert LoopGuard.search_churn_warning(search_state) == 0

    # 3. Graceful final-step wrap-up strips tools on the last step and returns done
    seen_tools = []

    class ToolCaptureLLM:
        def __init__(self):
            self.n = 0

        async def stream(self, agent, messages, tools):
            seen_tools.append([t["function"]["name"] for t in tools])
            self.n += 1
            if tools:
                resp = LLMResponse(
                    tool_calls=[ToolCall(f"c{self.n}", "read_file", json.dumps({"path": f"f{self.n}.txt"}))],
                    usage=TokenUsage(10, 5),
                )
            else:
                resp = LLMResponse(content="已基于已有结果收尾交付", usage=TokenUsage(10, 5))
            if resp.content:
                yield StreamChunk(delta=resp.content)
            yield StreamChunk(response=resp)

    gateway = ToolGateway()
    gateway.register(
        Tool(
            "read_file",
            "read",
            {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
            lambda a, c: {"ok": True},
            "allow",
        )
    )
    agent = Agent(id="ops", name="执行官", role="o", system_prompt="sys", allowed_tools=["read_file"])
    runner = AgentRunner(ToolCaptureLLM(), gateway, max_steps=4)
    events = [e async for e in runner.run_stream(agent, "执行任务")]
    assert seen_tools[-1] == []
    assert events[-1]["result"].status == "done"
    assert "收尾交付" in events[-1]["result"].content


def test_reasoning_effort_none_and_subtask_step_budget():
    from pathlib import Path
    from app.main import AgentInput

    payload = AgentInput(
        name="fast",
        role="fast",
        system_prompt="hi",
        allowed_tools=["read_file"],
        reasoning_effort="none",
    )
    assert payload.reasoning_effort == "none"
    assert Settings(_env_file=None).max_subtask_steps == 16
    html = Path("D:/projects/my-multi-agent/app/static/index.html").read_text(encoding="utf-8")
    assert 'value="none">关闭思考（极速）' in html
