import httpx
import pytest

from app.db.models import Agent, Approval, Clarification, Room, Task
from app.main import create_app
from tests.conftest import MockLLM


async def test_stop_command_is_scoped_and_bypasses_run_limit(settings):
    settings.max_concurrent_room_runs = 1
    llm = MockLLM()
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db, orch = app.state.db, app.state.orchestrator
        parent = db.save(
            Task(
                room_id="default",
                owner_agent="manager",
                title="parent",
                description="x",
                status="in_progress",
            )
        )
        child = db.save(
            Task(
                room_id="default",
                owner_agent="ops",
                parent_id=parent.id,
                title="child",
                description="x",
                status="needs_you",
            )
        )
        done = db.save(
            Task(
                room_id="default",
                owner_agent="ops",
                parent_id=child.id,
                title="done",
                description="x",
                status="done",
                result="keep",
            )
        )
        other_room = db.save(Room(name="other"))
        other = db.save(
            Task(
                room_id=other_room.id, owner_agent="ops", title="other", description="x", status="in_progress"
            )
        )
        approval = db.save(Approval(task_id=child.id, agent_id="ops", tool_name="run_shell", snapshot={}))
        question = db.save(Clarification(task_id=child.id, agent_id="ops", question="which?"))
        room = db.get(Room, "default")
        room.reply_targets = ["researcher"]
        db.save(room)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            response = await client.post("/api/rooms/default/messages", json={"content": "@执行官 停止"})
            assert response.status_code == 202
            assert db.get(Task, child.id).status == "cancelled"
            assert db.get(Task, parent.id).status == "in_progress"
            assert db.get(Task, done.id).status == "done" and db.get(Task, done.id).result == "keep"
            assert db.get(Task, other.id).status == "in_progress"
            assert db.get(Approval, approval.id).status == "cancelled"
            assert db.get(Clarification, question.id).status == "cancelled"
            assert db.get(Room, "default").reply_targets == ["researcher"]
            assert db.get(Task, response.json()["task_id"]).status == "done"
            again = await orch.submit("default", "@ops 停止执行！")
            assert "没有" in again.result
            assert not llm.inputs


async def test_stop_all_cancels_descendants_and_custom_agents(settings):
    llm = MockLLM()
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db, orch = app.state.db, app.state.orchestrator
        db.save(Agent(id="custom", name="小文", role="writer", system_prompt="write", is_custom=True))
        parent = db.save(
            Task(room_id="default", owner_agent="manager", title="p", description="x", status="in_progress")
        )
        child = db.save(
            Task(
                room_id="default",
                owner_agent="custom",
                parent_id=parent.id,
                title="c",
                description="x",
                status="in_progress",
            )
        )
        result = await orch.submit("default", "@所有人 停止")
        assert "2 个未完成任务" in result.result
        assert all(db.get(Task, task.id).status == "cancelled" for task in [parent, child])
        assert not llm.inputs


@pytest.mark.parametrize(
    "text", ["@ops 停止使用旧接口，创建新接口", "@ops 解释停止指令", "停止", "@ops 不要停止"]
)
async def test_only_explicit_stop_commands_are_intercepted(settings, text):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        assert await app.state.orchestrator.stop_agents_command("default", text) is None


async def test_dm_accepts_plain_stop(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        db = app.state.db
        room = db.save(Room(name="private", kind="dm", agent_ids=["ops"]))
        task = db.save(
            Task(room_id=room.id, owner_agent="ops", title="work", description="x", status="in_progress")
        )
        result = await app.state.orchestrator.submit(room.id, "停止")
        assert result.status == "done" and db.get(Task, task.id).status == "cancelled"
