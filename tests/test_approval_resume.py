import json

import pytest

from app.llm.types import LLMResponse, ToolCall
from app.runtime.runner import AgentRunner
from tests.conftest import MockLLM


@pytest.mark.parametrize("approved", [True, False])
async def test_snapshot_resume_preserves_remaining_calls(agent, gateway, approved):
    mock = MockLLM(
        [
            LLMResponse(
                tool_calls=[ToolCall("ask", "danger", "{}"), ToolCall("next", "echo", '{"after": true}')]
            ),
            LLMResponse("收尾"),
        ]
    )
    runner = AgentRunner(mock, gateway)
    events = [e async for e in runner.run_stream(agent, "任务")]
    result = events[-1]["result"]
    assert result.status == "approval_required"
    snapshot = json.loads(json.dumps(result.snapshot))
    output = (
        await gateway.execute(agent, "danger", {}, bypass_ask=True)
        if approved
        else "User denied execution of tool danger"
    )
    runner.accept_result(snapshot, output)
    resumed = [e async for e in runner.resume(agent, snapshot)]
    assert resumed[-1]["result"].status == "done"
    tool_messages = [m for m in mock.inputs[-1][1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["ask", "next"]
    assert json.loads(tool_messages[1]["content"]) == {"after": True}
