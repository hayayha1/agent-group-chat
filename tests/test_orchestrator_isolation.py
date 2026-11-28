import asyncio
import copy
import json

import pytest

from app.db.models import Approval, Message, Task
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.runtime.orchestrator import Orchestrator
from app.tools.gateway import ToolGateway
from app.tools.orchestrator_tools import register_dispatch


class Events:
    def __init__(self):
        self.events = []

    async def broadcast(self, room_id, event):
        self.events.append((room_id, copy.deepcopy(event)))

    async def broadcast_all(self, event):
        self.events.append(("all", copy.deepcopy(event)))


class TeamLLM:
    def __init__(self):
        self.inputs, self.active, self.peak = [], 0, 0

    async def stream(self, agent, messages, tools):
        self.inputs.append((agent.id, copy.deepcopy(messages)))
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.02)
        self.active -= 1
        results = [m for m in messages if m["role"] == "tool"]
        if agent.id == "manager" and not results:
            response = LLMResponse(
                "我将安排团队并行处理。",
                [
                    ToolCall(
                        "dispatch1",
                        "dispatch_subtasks",
                        json.dumps(
                            {
                                "subtasks": [
                                    {
                                        "id": "art",
                                        "agent_id": "artist",
                                        "title": "设计",
                                        "instruction": "设计海报",
                                        "steps": ["执行任务"],
                                    },
                                    {
                                        "id": "research",
                                        "agent_id": "researcher",
                                        "title": "调研",
                                        "instruction": "调研趋势",
                                        "steps": ["执行任务"],
                                    },
                                    {
                                        "id": "gpu",
                                        "agent_id": "ops",
                                        "title": "GPU",
                                        "instruction": "检查 GPU",
                                        "steps": ["执行任务"],
                                    },
                                ]
                            }
                        ),
                    )
                ],
            )
        elif agent.id == "ops" and not results:
            response = LLMResponse(tool_calls=[ToolCall("shell1", "run_shell", '{"command":"nvidia-smi"}')])
        elif agent.id != "manager" and not any(m["tool_call_id"] == "step1" for m in results):
            response = LLMResponse(
                tool_calls=[ToolCall("step1", "update_step", '{"step_id":"s1","status":"done"}')]
            )
        else:
            response = LLMResponse("团队汇总" if agent.id == "manager" else agent.id + "-result")
        yield StreamChunk(delta=response.content)
        yield StreamChunk(response=response)


async def until(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.01)


def make_orchestrator(db, settings, client, gateway):
    ws = Events()
    orchestrator = Orchestrator(db, settings, client, gateway, ws)
    register_dispatch(gateway, orchestrator)
    return orchestrator, ws


@pytest.mark.parametrize("approved", [True, False])
async def test_parallel_isolation_approval_and_summary(db, settings, gateway, approved):
    executions = []
    from app.tools.gateway import Tool

    gateway.register(
        Tool("run_shell", "shell", {}, lambda args, ctx: executions.append(args) or "GPU ok", "ask")
    )
    client = TeamLLM()
    orchestrator, ws = make_orchestrator(db, settings, client, gateway)
    db.save(Message(room_id="default", sender_type="user", sender_id="user", content="MAIN_HISTORY_SECRET"))
    root = await orchestrator.submit("default", "处理三项任务")
    try:
        await until(lambda: db.list(Approval))
        approval = db.list(Approval)[0]
        assert db.get(Task, approval.task_id).status == "needs_you"
        assert not executions
        assert client.peak >= 2
        workers = [(id_, messages) for id_, messages in client.inputs if id_ != "manager"]
        assert workers and all("MAIN_HISTORY_SECRET" not in json.dumps(messages) for _, messages in workers)
        assert all(
            len(next(messages for owner, messages in workers if owner == id_)) == 2
            for id_ in {owner for owner, _ in workers}
        )
        await orchestrator.decide(approval.id, approved)
        await until(lambda: db.get(Task, root.id).status == "done")
        assert len(executions) == int(approved)
        assert db.get(Approval, approval.id).status == ("approved" if approved else "denied")
        summaries = db.list(Message, Message.msg_type == "summary")
        assert len(summaries) == 1 and summaries[0].sender_id == "manager"
        assert all(m.msg_type in {"chat", "milestone", "approval_card", "summary"} for m in db.list(Message))
        assert all(e["agent_id"] == "manager" for _, e in ws.events if e["type"] == "agent_stream_delta")
        final_context = [m for id_, m in client.inputs if id_ == "manager"][-1]
        result = json.loads(final_context[-1]["content"])
        assert len(result) == 3 and all(t["status"] == "done" for t in result)
    finally:
        await orchestrator.shutdown()


async def test_dependencies_only_inject_explicit_result(db, settings):
    from tests.conftest import MockLLM

    client = MockLLM([LLMResponse("EXPLICIT_RESULT"), LLMResponse("final")])
    orchestrator, _ = make_orchestrator(db, settings, client, ToolGateway())
    parent = db.save(
        Task(room_id="default", title="parent", description="HIDDEN_PARENT", owner_agent="manager")
    )
    specs = {
        "subtasks": [
            {"id": "a", "agent_id": "researcher", "title": "first", "instruction": "FIRST"},
            {"id": "b", "agent_id": "artist", "title": "next", "instruction": "SECOND", "depends_on": ["a"]},
        ]
    }
    try:
        result = await orchestrator.dispatch(specs, {"task_id": parent.id, "tool_call_id": "d"})
        assert len(result) == 2
        second = client.inputs[1][1]
        assert "EXPLICIT_RESULT" in second[-1]["content"]
        assert "HIDDEN_PARENT" not in json.dumps(second)
        # Replaying an interrupted dispatch does not create or rerun children.
        await orchestrator.dispatch(specs, {"task_id": parent.id, "tool_call_id": "d"})
        assert len(client.inputs) == 2
    finally:
        await orchestrator.shutdown()


@pytest.mark.parametrize("dependencies", [["missing"], ["a"]])
async def test_invalid_dependency_rejected_before_task_creation(db, settings, dependencies):
    from tests.conftest import MockLLM

    orchestrator, _ = make_orchestrator(db, settings, MockLLM(), ToolGateway())
    with pytest.raises(ValueError):
        await orchestrator.dispatch(
            {
                "subtasks": [
                    {
                        "id": "a",
                        "agent_id": "artist",
                        "title": "a",
                        "instruction": "task",
                        "depends_on": dependencies,
                    }
                ]
            },
            {"task_id": "none", "tool_call_id": "d"},
        )
    assert not db.list(Task)


async def test_pending_approval_survives_restart(db, settings, gateway):
    from app.tools.gateway import Tool

    gateway.register(Tool("run_shell", "shell", {}, lambda args, ctx: "OK", "ask"))
    client = TeamLLM()
    first, _ = make_orchestrator(db, settings, client, gateway)
    root = await first.submit("default", "运行团队任务")
    await until(lambda: db.list(Approval))
    approval = db.list(Approval)[0]
    await first.shutdown()
    second, _ = make_orchestrator(db, settings, client, gateway)
    try:
        await second.recover()
        await second.decide(approval.id, True)
        await until(lambda: db.get(Task, root.id).status == "done")
        assert len(db.list(Task)) == 4
        assert len(db.list(Approval)) == 1
        assert len(db.list(Message, Message.msg_type == "summary")) == 1
    finally:
        await second.shutdown()


async def test_interrupted_approved_tool_is_not_replayed(db, settings, gateway):
    from app.tools.gateway import Tool

    executions = []
    gateway.register(Tool("run_shell", "shell", {}, lambda args, ctx: executions.append(args), "ask"))
    client = TeamLLM()
    first, _ = make_orchestrator(db, settings, client, gateway)
    root = await first.submit("default", "运行团队任务")
    await until(lambda: db.list(Approval))
    approval = db.list(Approval)[0]
    approval.status = "executing"
    db.save(approval)
    await first.shutdown()
    second, _ = make_orchestrator(db, settings, client, gateway)
    try:
        await second.recover()
        await until(lambda: db.get(Task, root.id).status == "done")
        assert not executions
        assert db.get(Approval, approval.id).status == "interrupted"
        assert db.get(Task, approval.task_id).status == "failed"
    finally:
        await second.shutdown()
