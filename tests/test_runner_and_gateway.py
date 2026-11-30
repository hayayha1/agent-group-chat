import asyncio
import json

import pytest

from app.db.models import Agent
from app.llm.client import LLMConcurrencyPool
from app.llm.types import LLMResponse, ToolCall
from app.runtime.runner import AgentRunner
from app.tools.builtin import Builtins
from app.tools.gateway import ApprovalRequired
from tests.conftest import MockLLM


async def test_allow_ask_block(agent, gateway):
    assert await gateway.execute(agent, "echo", {"ok": True}) == {"ok": True}
    with pytest.raises(ApprovalRequired):
        await gateway.execute(agent, "danger", {})
    assert await gateway.execute(agent, "danger", {}, bypass_ask=True) == "executed"
    gateway.tools["danger"].policy = "block"
    with pytest.raises(PermissionError):
        await gateway.execute(agent, "danger", {}, bypass_ask=True)
    with pytest.raises(PermissionError):
        await gateway.execute(agent, "unknown", {})
    agent.allowed_tools = []
    with pytest.raises(PermissionError):
        await gateway.execute(agent, "echo", {})


async def test_ask_first_still_requires_approval_for_allowed_tools(agent, gateway):
    agent.autonomy = "ask_first"
    with pytest.raises(ApprovalRequired):
        await gateway.execute(agent, "echo", {})
    assert await gateway.execute(agent, "echo", {}, bypass_ask=True) == {}


async def test_file_sandbox(settings):
    tools = Builtins(settings, None)
    await tools.write_file({"path": "output/note.txt", "content": "你好"}, {})
    assert await tools.read_file({"path": "output/note.txt"}, {}) == "1| 你好"
    for path in ["../escape.txt", str(settings.workspace_dir.parent / "outside")]:
        with pytest.raises(PermissionError):
            tools.path(path)


async def test_invalid_tool_arguments_rejected(settings):
    from app.tools.gateway import ToolGateway

    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    agent = Agent(id="test", name="test", role="test", system_prompt="test", allowed_tools=["write_file"])
    for arguments in [
        {"path": "a"},
        {"path": 2, "content": "x"},
        {"path": "a", "content": "x", "unknown": True},
    ]:
        with pytest.raises(ValueError):
            await gateway.execute(agent, "write_file", arguments)


async def test_private_network_blocked(settings):
    tools = Builtins(settings, None)
    for url in ["file:///etc/passwd", "http://127.0.0.1", "http://[::1]", "http://169.254.169.254"]:
        with pytest.raises((ValueError, PermissionError)):
            await tools.public_url(url)


async def test_concurrency_pool():
    pool = LLMConcurrencyPool(2)
    active, maximum = 0, 0

    async def request():
        nonlocal active, maximum
        async with pool.semaphore:
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(request() for _ in range(9)))
    assert maximum == 2


async def test_runner_tool_loop_and_step_limit(agent, gateway):
    mock = MockLLM([LLMResponse(tool_calls=[ToolCall("one", "echo", '{"value": 42}')]), LLMResponse("汇总")])
    events = [e async for e in AgentRunner(mock, gateway).run_stream(agent, "任务")]
    assert events[-1]["result"].content == "汇总"
    assert json.loads(mock.inputs[-1][1][-1]["content"]) == {"value": 42}
    endless = MockLLM([LLMResponse(tool_calls=[ToolCall("one", "echo", "{}")])])
    events = [e async for e in AgentRunner(endless, gateway, max_steps=1).run_stream(agent, "任务")]
    assert events[-1]["result"].status == "failed"


def test_seed_and_wal(db):
    assert len(db.list(Agent)) == 4
    with db.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
