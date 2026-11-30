from datetime import timedelta

import httpx

from app.db.models import Agent, Message, Task, Trigger, now
from app.llm.types import LLMResponse, ToolCall
from app.main import create_app
from app.runtime.skills import discover_skills, load_skill
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import until


async def test_skill_discovery_lazy_load_and_explicit_activation(settings):
    folder = settings.workspace_dir / ".skills" / "review"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\nname: review\ndescription: Inspect code\n---\nPRIVATE_SKILL_BODY", encoding="utf-8"
    )
    (folder / "reference.txt").write_text("reference", encoding="utf-8")
    metadata = discover_skills(settings.workspace_dir)
    assert metadata[0]["name"] == "review" and "PRIVATE_SKILL_BODY" not in str(metadata)
    assert load_skill("review", settings.workspace_dir)["references"] == ["reference.txt"]
    llm = MockLLM()
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        first = await app.state.orchestrator.submit("default", "创建文件")
        await until(lambda: app.state.db.get(Task, first.id).status == "done")
        assert "review: Inspect code" in str(llm.inputs[-1][1]) and "PRIVATE_SKILL_BODY" not in str(
            llm.inputs[-1][1]
        )
        second = await app.state.orchestrator.submit("default", "/review 检查代码")
        await until(lambda: app.state.db.get(Task, second.id).status == "done")
        assert "PRIVATE_SKILL_BODY" in str(llm.inputs[-1][1])
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            assert (await client.get("/api/skills?room_id=default")).json()[0]["name"] == "review"


async def test_quiet_marker_does_not_hide_real_tool_failures(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        task = app.state.db.save(
            Task(
                room_id="default",
                owner_agent="manager",
                title="failed check",
                description="x",
                quiet_if_ok=True,
                tool_receipts=[{"tool": "read_file", "ok": False}],
            )
        )
        await app.state.orchestrator.finish(task.id, "done", "[NO_ACTION] ok")
        assert app.state.db.get(Task, task.id).status == "failed"
        assert len(app.state.db.list(Message)) == 1


async def test_cron_quiet_success_and_exception_report(settings):
    app = create_app(settings, MockLLM([LLMResponse("[NO_ACTION] 一切正常"), LLMResponse("发现磁盘告警")]))
    async with app.router.lifespan_context(app):
        db = app.state.db
        trigger = db.save(
            Trigger(
                room_id="default",
                name="watch",
                kind="cron",
                interval_seconds=60,
                prompt_template="巡检项目",
                next_run_at=now() - timedelta(seconds=1),
            )
        )
        await app.state.scheduler.tick()
        await until(lambda: db.get(Trigger, trigger.id).last_status == "done")
        assert db.list(Message) == []
        assert "[NO_ACTION]" in db.get(Trigger, trigger.id).last_summary
        task = await app.state.scheduler.fire(trigger.id)
        await until(lambda: db.get(Task, task.id).status == "done")
        assert [m.content for m in db.list(Message)] == ["发现磁盘告警"]


async def test_webhook_auth_payload_and_secret_redaction(settings):
    settings.access_token = "application-secret"
    llm = MockLLM([LLMResponse("[NO_ACTION] ok")])
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            response = await client.post(
                "/api/rooms/default/triggers",
                headers={"Authorization": "Bearer application-secret"},
                json={"name": "hook", "kind": "webhook", "prompt_template": "检查入站事件 {payload}"},
            )
            assert response.status_code == 201
            trigger = response.json()
            key = trigger["webhook_secret"]
            assert (
                await client.post("/api/hooks/" + trigger["id"], headers={"X-Trigger-Secret": "bad"}, json={})
            ).status_code == 403
            assert (
                await client.post(
                    "/api/hooks/" + trigger["id"], headers=[(b"X-Trigger-Secret", b"\xff")], json={}
                )
            ).status_code == 403
            response = await client.post(
                "/api/hooks/" + trigger["id"],
                headers={"X-Trigger-Secret": key},
                json={"event": "DEMO_PAYLOAD"},
            )
            assert response.status_code == 202
            await until(lambda: app.state.db.get(Task, response.json()["task_id"]).status == "done")
            assert "DEMO_PAYLOAD" in str(llm.inputs[-1][1])
            listed = (
                await client.get(
                    "/api/rooms/default/triggers", headers={"Authorization": "Bearer application-secret"}
                )
            ).json()
            assert key not in str(listed) and "webhook_secret" not in listed[0]


async def test_triggered_shell_still_requires_approval_and_cannot_reenter(settings):
    llm = MockLLM([LLMResponse(tool_calls=[ToolCall("shell", "run_shell", '{"command":"echo test"}')])])
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db = app.state.db
        agent = db.get(Agent, "manager")
        agent.permission_mode = "ask_for_approval"
        agent.allowed_tools = list(dict.fromkeys([*agent.allowed_tools, "run_shell"]))
        db.save(agent)
        trigger = db.save(
            Trigger(
                room_id="default",
                name="ask",
                kind="webhook",
                prompt_template="执行命令",
                webhook_secret="fixture",
            )
        )
        task = await app.state.scheduler.fire(trigger.id)
        await until(lambda: db.get(Task, task.id).status == "needs_you")
        assert any(m.msg_type == "approval_card" for m in db.list(Message))
        import pytest

        with pytest.raises(ValueError):
            await app.state.scheduler.fire(trigger.id)
        await app.state.orchestrator.submit("default", "@manager 停止")
        assert db.get(Task, task.id).status == "cancelled"
