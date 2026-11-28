import asyncio

import pytest
import httpx

from app.db.models import Message, Room, Task
from app.llm.types import LLMResponse, StreamChunk
from app.main import create_app
from app.runtime.orchestrator import RoomBusy
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


async def test_followup_routes_persist_and_remain_member_scoped(db, settings):
    client = MockLLM()
    orch, _ = make_orchestrator(db, settings, client, ToolGateway())
    try:
        first = await orch.submit("default", "@所有人 你好")
        await until(lambda: db.get(Task, first.id).status == "done")
        second = await orch.submit("default", "介绍下你的能力")
        await until(lambda: db.get(Task, second.id).status == "done")
        children = db.list(Task, Task.parent_id == second.id)
        assert {t.owner_agent for t in children} == {"manager", "artist", "researcher", "ops"}
        for child in children:
            messages = next(
                messages for owner, messages in reversed(client.inputs) if owner == child.owner_agent
            )
            assert len(messages) >= 4
            assert all(m["role"] in {"system", "user", "assistant"} for m in messages)
        third = await orch.submit("default", "@researcher 解释RAG")
        await until(lambda: db.get(Task, third.id).status == "done")
        fourth = await orch.submit("default", "还有哪些优点？")
        await until(lambda: db.get(Task, fourth.id).status == "done")
        assert db.get(Task, fourth.id).owner_agent == "researcher"
        assert "解释RAG" in str(client.inputs[-1][1])
        assert db.get(Room, "default").reply_targets == ["researcher"]
        restarted, _ = make_orchestrator(db, settings, client, ToolGateway())
        await restarted.recover()
        fifth = await restarted.submit("default", "再举个例子")
        await until(lambda: db.get(Task, fifth.id).status == "done")
        assert db.get(Task, fifth.id).owner_agent == "researcher"
        await restarted.shutdown()
        command = await orch.submit("default", "/compact")
        await until(lambda: db.get(Task, command.id).status == "done")
        assert not db.list(Task, Task.parent_id == command.id)
        assert db.get(Room, "default").reply_targets == ["researcher"]
    finally:
        await orch.shutdown()


async def test_edit_replaces_question_cancels_original_and_invalidates_summary(db, settings):
    client = MockLLM([LLMResponse("old answer"), LLMResponse("new answer")])
    orch, events = make_orchestrator(db, settings, client, ToolGateway())
    try:
        task = await orch.submit("default", "@researcher old question")
        await until(lambda: db.get(Task, task.id).status == "done")
        message = db.list(Message, Message.sender_type == "user")[0]
        room = db.get(Room, "default")
        room.compacted_summary, room.compacted_until_msg_id = "stale old question", message.id
        db.save(room)
        changed, replacement = await orch.edit_message(message.id, "new question", revision=0)
        await until(lambda: db.get(Task, replacement.id).status == "done")
        assert changed.id == message.id and changed.revision == 1 and changed.edited_at
        assert db.get(Task, replacement.id).owner_agent == "researcher"
        assert db.get(Task, task.id).status == "cancelled"
        assert (
            db.list(Message, Message.task_id == task.id, Message.sender_type == "agent")[0].status
            == "superseded"
        )
        assert "old question" not in str(client.inputs[-1][1])
        assert db.get(Room, "default").compacted_summary == ""
        assert len(db.list(Message, Message.sender_type == "user")) == 1
        assert any(e["type"] == "message_updated" for _, e in events.events)
        with pytest.raises(RoomBusy):
            await orch.edit_message(message.id, "stale edit", revision=0)
        agent_message = db.list(Message, Message.task_id == replacement.id, Message.sender_type == "agent")[0]
        with pytest.raises(PermissionError):
            await orch.edit_message(agent_message.id, "not mine")
    finally:
        await orch.shutdown()


async def test_recall_running_request_prevents_late_reply_and_restores_audience(db, settings):
    release = asyncio.Event()

    class Slow:
        async def stream(self, agent, messages, tools):
            await release.wait()
            yield StreamChunk(response=LLMResponse("should not appear"))

    orch, _ = make_orchestrator(db, settings, Slow(), ToolGateway())
    try:
        task = await orch.submit("default", "@所有人 你好")
        await until(lambda: len(db.list(Task, Task.parent_id == task.id)) == 4)
        message = db.list(Message, Message.sender_type == "user")[0]
        recalled = await orch.recall_message(message.id, revision=0)
        release.set()
        assert recalled.status == "recalled" and recalled.content == ""
        assert all(t.status == "cancelled" and not t.show_on_board for t in db.list(Task))
        assert not db.list(Message, Message.msg_type == "summary")
        assert db.get(Room, "default").reply_targets == ["manager"]
        assert not orch.compactor.messages("default")
    finally:
        await orch.shutdown()


async def test_editing_older_message_does_not_change_current_audience(db, settings):
    orch, _ = make_orchestrator(db, settings, MockLLM(), ToolGateway())
    try:
        first = await orch.submit("default", "@artist 你好")
        await until(lambda: db.get(Task, first.id).status == "done")
        old = db.list(Message, Message.task_id == first.id, Message.sender_type == "user")[0]
        second = await orch.submit("default", "@ops 你好")
        await until(lambda: db.get(Task, second.id).status == "done")
        _, edited = await orch.edit_message(old.id, "@researcher 你好", 0)
        await until(lambda: db.get(Task, edited.id).status == "done")
        assert db.get(Room, "default").reply_targets == ["ops"]
        followup = await orch.submit("default", "再介绍一下")
        await until(lambda: db.get(Task, followup.id).status == "done")
        assert db.get(Task, followup.id).owner_agent == "ops"
    finally:
        await orch.shutdown()


async def test_message_action_api_validation(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            response = await client.post("/api/rooms/default/messages", json={"content": "你好"})
            task_id = response.json()["task_id"]
            await until(lambda: app.state.db.get(Task, task_id).status == "done")
            messages = (await client.get("/api/rooms/default/state")).json()["messages"]
            user, answer = messages
            assert (
                await client.patch(f"/api/messages/{answer['id']}", json={"content": "x"})
            ).status_code == 403
            assert (
                await client.patch(f"/api/messages/{user['id']}", json={"content": "  "})
            ).status_code == 422
            updated = await client.patch(
                f"/api/messages/{user['id']}", json={"content": "你好！", "revision": 0}
            )
            assert updated.status_code == 200 and updated.json()["message"]["revision"] == 1
            assert (
                await client.post(f"/api/messages/{user['id']}/recall", json={"revision": 0})
            ).status_code == 409
            assert (await client.post(f"/api/messages/{user['id']}/recall", json={"revision": 1})).json()[
                "status"
            ] == "recalled"
            assert (await client.post("/api/messages/99999/recall", json={})).status_code == 404
