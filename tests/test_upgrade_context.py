import asyncio

import pytest

from app.db.models import Agent, Approval, Message, Room, Task
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.runtime.compaction import Compactor
from app.runtime.orchestrator import RoomBusy
from app.tools.gateway import Tool, ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


def history(db, count=6):
    return [
        db.save(Message(room_id="default", sender_type="user", sender_id="user", content=f"earlier-{i}"))
        for i in range(count)
    ]


async def test_auto_compaction_and_summary_merge(db, settings):
    settings.compact_trigger_messages, settings.keep_recent_messages = 4, 2
    original = history(db)
    mock = MockLLM([LLMResponse("preserved commitments")])
    compactor = Compactor(db, settings, mock)
    context = await compactor.build("default", db.get(Agent, "manager"))
    assert len(context) == 3 and context[0]["role"] == "system"
    assert "preserved commitments" in context[0]["content"]
    assert [m["content"] for m in context[1:]] == ["earlier-4", "earlier-5"]
    assert db.get(Room, "default").compacted_until_msg_id == original[3].id
    for i in range(4):
        db.save(Message(room_id="default", sender_type="user", sender_id="user", content=f"later-{i}"))
    mock.responses.append(LLMResponse("merged commitments"))
    context = await compactor.build("default", db.get(Agent, "manager"))
    assert "preserved commitments" in mock.inputs[-1][1][-1]["content"]
    assert "merged commitments" in context[0]["content"]
    assert len(db.list(Message)) == 10  # Original messages remain available in the UI.


async def test_compaction_failure_does_not_advance_or_drop_history(db, settings):
    settings.compact_trigger_messages, settings.keep_recent_messages = 4, 2
    history(db)
    compactor = Compactor(db, settings, MockLLM([LLMResponse("")]))
    with pytest.raises(ValueError):
        await compactor.build("default", db.get(Agent, "manager"))
    assert db.get(Room, "default").compacted_until_msg_id == 0
    assert len(compactor.plain("default")) == 6


async def test_manual_compaction_and_direct_worker_never_receives_summary(db, settings):
    settings.keep_recent_messages = 2
    history(db)
    client = MockLLM([LLMResponse("SECRET_MAIN_SUMMARY"), LLMResponse("worker-result")])
    orch, _ = make_orchestrator(db, settings, client, ToolGateway())
    try:
        command = await orch.submit("default", "/compact")
        await until(lambda: db.get(Task, command.id).status == "done")
        assert not db.get(Task, command.id).show_on_board
        assert db.get(Room, "default").compacted_summary == "SECRET_MAIN_SUMMARY"
        worker = await orch.submit("default", "@artist isolated task")
        await until(lambda: db.get(Task, worker.id).status == "done")
        messages = client.inputs[-1][1]
        assert len(messages) == 2 and messages[-1]["content"] == "isolated task"
        assert all("SECRET_MAIN_SUMMARY" not in m["content"] for m in messages)
    finally:
        await orch.shutdown()


async def test_room_concurrency_cap_and_task_bound_streams(db, settings):
    settings.max_concurrent_room_runs = 2
    release = asyncio.Event()

    class Slow:
        async def stream(self, agent, messages, tools):
            await release.wait()
            text = messages[-1]["content"]
            yield StreamChunk(delta=text)
            yield StreamChunk(response=LLMResponse(text))

    orch, ws = make_orchestrator(db, settings, Slow(), ToolGateway())
    try:
        one, two = await asyncio.gather(
            orch.submit("default", "request-A"), orch.submit("default", "request-B")
        )
        assert one.id != two.id
        with pytest.raises(RoomBusy):
            await orch.submit("default", "request-C")
        release.set()
        await until(lambda: all(db.get(Task, task.id).status == "done" for task in [one, two]))
        streams = {e["task_id"]: e["delta"] for _, e in ws.events if e["type"] == "agent_stream_delta"}
        assert streams == {one.id: "request-A", two.id: "request-B"}
        users = db.list(Message, Message.sender_type == "user")
        assert {m.task_id for m in users} == {one.id, two.id}
        third = await orch.submit("default", "request-C")
        await until(lambda: db.get(Task, third.id).status == "done")
    finally:
        await orch.shutdown()


async def test_character_threshold_compacts_short_message_count(db, settings):
    settings.compact_trigger_chars, settings.keep_recent_messages = 100, 1
    for _ in range(3):
        db.save(Message(room_id="default", sender_type="user", sender_id="user", content="x" * 60))
    client = MockLLM([LLMResponse("summary 1"), LLMResponse("summary 2")])
    context = await Compactor(db, settings, client).build("default", db.get(Agent, "manager"))
    assert len(client.inputs) == 2 and len(context) == 2


async def test_waiting_approval_does_not_block_another_request(db, settings):
    client = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("p", "plan_steps", '{"steps":["处理审批"]}')]),
            LLMResponse(tool_calls=[ToolCall("s", "run_shell", '{"command":"echo safe"}')]),
        ]
    )
    gateway = ToolGateway()
    gateway.register(Tool("run_shell", "shell", {}, lambda args, ctx: "ok", "ask"))
    orch, _ = make_orchestrator(db, settings, client, gateway)
    try:
        blocked = await orch.submit("default", "@ops 检查环境")
        await until(lambda: db.list(Approval))
        client.responses.append(LLMResponse("独立请求已完成"))
        independent = await orch.submit("default", "你好")
        await until(lambda: db.get(Task, independent.id).status == "done")
        assert db.get(Task, blocked.id).status == "needs_you"
        client.responses.extend(
            [
                LLMResponse(tool_calls=[ToolCall("u", "update_step", '{"step_id":"s1","status":"done"}')]),
                LLMResponse("已尊重拒绝并收尾"),
            ]
        )
        await orch.decide(db.list(Approval)[0].id, False)
        await until(lambda: db.get(Task, blocked.id).status == "done")
        summaries = db.list(Message, Message.msg_type == "summary")
        assert {m.task_id for m in summaries} == {blocked.id, independent.id}
    finally:
        await orch.shutdown()
