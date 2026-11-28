import asyncio

import httpx
import pytest

from app.db.models import Approval, ConversationGrant, Memory, Message, Room, Task
from app.db.seed import seed
from app.llm.types import LLMResponse, StreamChunk
from app.main import create_app
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


async def test_delete_cleans_related_records_preserves_other_room_and_files(db, settings):
    other = db.save(Room(name="保留"))
    task = db.save(
        Task(room_id="default", title="工作", description="工作", owner_agent="ops", status="needs_you")
    )
    db.save(Approval(task_id=task.id, agent_id="ops", tool_name="run_shell"))
    db.save(Memory(room_id="default", agent_id="ops", content="记忆"))
    db.save(ConversationGrant(room_id="default", agent_id="ops", tool_name="run_shell"))
    db.save(Message(room_id="default", content="旧消息"))
    retained = db.save(Message(room_id=other.id, content="保留消息"))
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    artifact = settings.workspace_dir / "result.txt"
    artifact.write_text("keep")
    orch, events = make_orchestrator(db, settings, MockLLM(), ToolGateway())
    try:
        result = await orch.delete_room("default")
        assert result["fallback_room_id"] == other.id
        assert not db.get(Room, "default")
        assert (
            not db.list(Task)
            and not db.list(Approval)
            and not db.list(Memory)
            and not db.list(ConversationGrant)
        )
        assert db.list(Message) == [retained] and artifact.read_text() == "keep"
        assert events.events[-1][0] == "all" and events.events[-1][1]["type"] == "room_deleted"
        seed(db)
        assert not db.get(Room, "default")
        with pytest.raises(LookupError):
            await orch.submit("default", "你好")
        with pytest.raises(LookupError):
            await orch.delete_room("default")
    finally:
        await orch.shutdown()


async def test_delete_stops_live_broadcast_and_creates_last_room_fallback(db, settings):
    release = asyncio.Event()

    class Slow:
        async def stream(self, agent, messages, tools):
            await release.wait()
            yield StreamChunk(response=LLMResponse("不应出现"))

    orch, _ = make_orchestrator(db, settings, Slow(), ToolGateway())
    try:
        task = await orch.submit("default", "@所有人 你好")
        await until(lambda: len(db.list(Task, Task.parent_id == task.id)) == 4)
        result = await orch.delete_room("default")
        release.set()
        await asyncio.sleep(0.03)
        assert not db.list(Task) and not db.list(Message)
        assert len(db.list(Room)) == 1 and db.get(Room, result["fallback_room_id"])
        seed(db)
        assert len(db.list(Room)) == 1
    finally:
        await orch.shutdown()


async def test_room_delete_endpoint(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            response = await client.delete("/api/rooms/default")
            assert response.status_code == 200
            assert response.json()["fallback_room_id"] != "default"
            assert (await client.delete("/api/rooms/default")).status_code == 404
            assert (
                await client.post("/api/rooms/default/messages", json={"content": "你好"})
            ).status_code == 404
