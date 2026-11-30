import asyncio

import httpx

from app.db.models import Agent, Approval, Clarification, Task
from app.main import create_app
from app.tools.shell import ShellRunner
from tests.conftest import MockLLM


def test_upgrade_migration_preserves_existing_agent_and_task(db):
    original = db.get(Agent, "manager")
    original.api_key = "fixture-secret"
    db.save(original)
    task = db.save(Task(room_id="default", owner_agent="manager", title="history", description="keep"))
    with db.engine.begin() as connection:
        for table, field in [
            ("agents", "avatar_key"),
            ("agents", "bubble_color"),
            ("tasks", "acceptance_criteria"),
            ("tasks", "tool_receipts"),
        ]:
            connection.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {field}")
    db.init()
    assert db.get(Agent, "manager").api_key == "fixture-secret"
    assert db.get(Agent, "manager").avatar_key is None
    assert db.get(Task, task.id).description == "keep"
    assert db.get(Task, task.id).tool_receipts == []


async def test_cancel_api_cancels_descendants_and_pending_decisions(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        db = app.state.db
        root = db.save(
            Task(
                room_id="default", owner_agent="manager", title="root", description="x", status="in_progress"
            )
        )
        child = db.save(
            Task(
                room_id="default",
                owner_agent="ops",
                parent_id=root.id,
                title="child",
                description="x",
                status="needs_you",
            )
        )
        approval = db.save(
            Approval(task_id=child.id, agent_id="ops", tool_name="run_shell", tool_args={}, snapshot={})
        )
        question = db.save(Clarification(task_id=child.id, agent_id="ops", question="which?", snapshot={}))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            response = await client.post(f"/api/tasks/{root.id}/cancel")
            assert response.status_code == 200
            assert set(response.json()["cancelled_ids"]) == {root.id, child.id}
            assert db.get(Task, child.id).status == "cancelled"
            assert db.get(Approval, approval.id).status == "cancelled"
            assert db.get(Clarification, question.id).status == "cancelled"
            assert (await client.post(f"/api/tasks/{root.id}/cancel")).json()["cancelled_ids"] == []
            assert (await client.post("/api/tasks/missing/cancel")).status_code == 404


async def test_agent_appearance_validation_and_persistence(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            body = dict(
                name="Designer",
                role="visual",
                system_prompt="Read images",
                allowed_tools=["view_image"],
                avatar_key="🦉",
                bubble_color="#FFE2EF",
            )
            response = await client.post("/api/agents", json=body)
            assert response.status_code == 201
            agent = response.json()
            assert agent["avatar_key"] == "🦉" and agent["bubble_color"] == "#ffe2ef"
            assert app.state.db.get(Agent, agent["id"]).avatar_key == "🦉"
            for color in ["red;background:url(x)", "#fff", "#000000"]:
                assert (
                    await client.put("/api/agents/" + agent["id"], json={**body, "bubble_color": color})
                ).status_code == 422
            assert (
                await client.put("/api/agents/" + agent["id"], json={**body, "avatar_key": "<img src=x>"})
            ).status_code == 422


async def test_shell_streams_before_completion_and_preserves_utf8(settings, monkeypatch):
    completed = False
    seen = []

    class Process:
        returncode = None

        def __init__(self):
            self.stdout = self
            self.parts = iter([b"\xe4", b"\xbd\xa0\xe5\xa5\xbd", b" final", b""])

        async def read(self, _):
            value = next(self.parts)
            if value == b" final":
                await asyncio.sleep(0.25)
            return value

        async def wait(self):
            nonlocal completed
            completed = True
            self.returncode = 0

    async def execute(*args, **kwargs):
        return Process()

    async def output(chunk):
        seen.append((chunk, completed))

    settings.shell_sandbox_mode = "host"
    monkeypatch.setattr("app.tools.shell.asyncio.create_subprocess_shell", execute)
    result = await ShellRunner(settings, settings.workspace_dir).run("test", on_output=output)
    assert "".join(chunk for chunk, _ in seen) == result["output"] == "你好 final"
    assert seen[0] == ("你好", False)
