import json

import pytest

from app.db.models import Message, Task
from app.llm.protocol import ProtocolStreamFilter, ToolProtocolError, normalize_response
from app.llm.types import LLMResponse, TokenUsage, ToolCall
from app.runtime.runner import AgentRunner
from app.runtime.intent import CHAT_GUIDANCE
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


def protocol(name="echo", value='{"x":1}', outer="calls", bar="｜｜"):
    def tag(body):
        closing = body.startswith("/")
        return f"<{'/' if closing else ''}{bar}DSML{bar} {body.lstrip('/')}>"

    return (
        tag(outer)
        + tag(f'invoke name="{name}"')
        + tag('parameter name="payload" string="false"')
        + value
        + tag("/parameter")
        + tag("/invoke")
        + tag("/" + outer)
    )


@pytest.mark.parametrize("outer", ["calls", "function_calls", "tool_calls"])
@pytest.mark.parametrize("bar", ["｜", "｜｜", "|", "||"])
def test_normalize_provider_variants_and_usage(outer, bar):
    raw = "先执行。\n" + protocol(value='["哈尔滨",85,0.55]', outer=outer, bar=bar)
    result = normalize_response(LLMResponse(raw, usage=TokenUsage(10, 20)))
    assert result.content == "先执行。\n"
    assert result.tool_calls[0].name == "echo"
    assert json.loads(result.tool_calls[0].arguments) == {"payload": ["哈尔滨", 85, 0.55]}
    assert result.usage == TokenUsage(10, 20)
    # Test every possible stream split, including inside each protocol delimiter.
    for split in range(len(raw) + 1):
        stream = ProtocolStreamFilter()
        output = stream.feed(raw[:split]) + stream.feed(raw[split:]) + stream.finish(result.content)
        assert output == result.content


def test_strings_fences_and_native_calls_are_not_duplicated():
    raw = protocol(value='"```python\\nprint(1)\\n``` <tag> &amp;"')
    parsed = normalize_response(LLMResponse(raw))
    assert "```python" in json.loads(parsed.tool_calls[0].arguments)["payload"]
    literal = "示例：\n```xml\n" + raw + "\n```"
    assert normalize_response(LLMResponse(literal)).tool_calls == []
    stream = ProtocolStreamFilter()
    assert "".join(stream.feed(c) for c in literal) + stream.finish(literal) == literal
    native = ToolCall("native", "echo", "{}")
    assert normalize_response(LLMResponse(raw, [native])).tool_calls == [native]


@pytest.mark.parametrize(
    "raw",
    [
        protocol()[:-2],
        protocol(value="[1,"),
        protocol(value="NaN"),
        '<｜DSML｜ invoke name="echo">',
        "<｜DSML｜ calls>",
        protocol().replace('string="false"', 'string="maybe"'),
    ],
)
def test_invalid_protocol_fails_closed(raw):
    with pytest.raises(ToolProtocolError):
        normalize_response(LLMResponse(raw))


async def test_runner_executes_decoded_calls_and_filters_raw_stream(agent, gateway):
    raw = protocol(value='{"文本":"你好"}')
    llm = MockLLM([LLMResponse("正在执行\n" + raw), LLMResponse("已完成")])
    events = [event async for event in AgentRunner(llm, gateway).run_stream(agent, "执行")]
    assert [e["name"] for e in events if e["type"] == "tool_result"] == ["echo"]
    assert "DSML" not in "".join(e["content"] for e in events if e["type"] == "delta")
    result = events[-1]["result"]
    assert result.status == "done" and result.content == "已完成"
    assert any(m["role"] == "tool" for m in llm.inputs[-1][1])


async def test_decoded_risky_calls_still_require_approval(agent, gateway):
    llm = MockLLM([LLMResponse(protocol(name="danger"))])
    events = [e async for e in AgentRunner(llm, gateway).run_stream(agent, "执行")]
    assert events[-1]["result"].status == "approval_required"
    assert not any(e["type"] == "tool_result" for e in events)


async def test_incomplete_protocol_repairs_once_then_fails(agent, gateway):
    llm = MockLLM([LLMResponse(protocol()[:-5]), LLMResponse(protocol()[:-5])])
    events = [e async for e in AgentRunner(llm, gateway).run_stream(agent, "执行")]
    assert len(llm.inputs) == 2
    assert events[-1]["result"].status == "failed"
    assert "DSML" not in "".join(e["content"] for e in events if e["type"] == "delta")


async def test_restart_recovers_unexecuted_protocol_once(db, settings):
    raw = protocol(name="plan_steps").replace('name="payload"', 'name="steps"').replace('{"x":1}', '["核算"]')
    task = db.save(
        Task(
            room_id="default",
            title="核算",
            description="核算电费",
            owner_agent="manager",
            status="done",
            result=raw,
            snapshot={
                "messages": [{"role": "assistant", "content": raw}],
                "pending": [],
                "step": 1,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            },
        )
    )
    old = db.save(Message(room_id="default", task_id=task.id, msg_type="summary", content=raw))
    llm = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("complete", "update_step", '{"step_id":"s1","status":"done"}')]),
            LLMResponse("核算完成"),
        ]
    )
    orch, _ = make_orchestrator(db, settings, llm, ToolGateway())
    try:
        await orch.recover()
        await until(lambda: db.get(Task, task.id).status == "done")
        assert db.get(Message, old.id).status == "superseded"
        assert db.get(Task, task.id).result == "核算完成"
        assert len(db.list(Message, Message.task_id == task.id, Message.status == "active")) == 1
        await orch.recover()
        assert db.get(Task, task.id).status == "done"
    finally:
        await orch.shutdown()


async def test_recovery_corrects_misrouted_document_request(db, settings):
    raw = protocol(name="plan_steps").replace('name="payload"', 'name="steps"').replace('{"x":1}', '["核算"]')
    task = db.save(
        Task(
            room_id="default",
            title="文档",
            description="收集采暖资料，计算费用，输出推荐文档",
            owner_agent="manager",
            status="done",
            intent="chat",
            show_on_board=False,
            result=raw,
            snapshot={
                "messages": [
                    {"role": "system", "content": "系统指令" + CHAT_GUIDANCE},
                    {"role": "assistant", "content": raw},
                ],
                "pending": [],
                "step": 1,
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            },
        )
    )
    orch, _ = make_orchestrator(db, settings, MockLLM(), ToolGateway())
    orch.recover_raw_tool_responses()
    recovered = db.get(Task, task.id)
    assert recovered.status == "todo" and recovered.intent == "work" and recovered.show_on_board
    assert CHAT_GUIDANCE not in recovered.snapshot["messages"][0]["content"]
    assert recovered.snapshot["pending"][0]["function"]["name"] == "plan_steps"


async def test_protocol_repair_can_return_a_valid_answer(agent, gateway):
    llm = MockLLM([LLMResponse(protocol()[:-5]), LLMResponse("修正后的完整回答")])
    events = [e async for e in AgentRunner(llm, gateway).run_stream(agent, "执行")]
    assert events[-1]["result"].status == "done"
    assert events[-1]["result"].content == "修正后的完整回答"


async def test_unknown_protocol_tool_cannot_bypass_whitelist(agent, gateway):
    llm = MockLLM([LLMResponse(protocol(name="run_shell")), LLMResponse("工具被拒绝")])
    events = [e async for e in AgentRunner(llm, gateway).run_stream(agent, "执行")]
    result = next(e for e in events if e["type"] == "tool_result")
    assert "PermissionError" in result["result"]["error"]
