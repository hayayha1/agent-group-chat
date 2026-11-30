import json

import httpx
from openai import AsyncOpenAI

from app.db.models import Agent, Approval, Clarification, Room, Task
from app.llm.client import OpenAICompatibleClient
from app.main import create_app
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import until


async def test_global_attention_aggregates_rooms_without_snapshots(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        db = app.state.db
        other = db.save(Room(name="other"))
        first = db.save(
            Task(room_id="default", owner_agent="manager", title="one", description="x", status="needs_you")
        )
        second = db.save(
            Task(room_id=other.id, owner_agent="ops", title="two", description="x", status="needs_you")
        )
        approval = db.save(
            Approval(
                task_id=first.id, agent_id="manager", tool_name="run_shell", snapshot={"secret": "hidden"}
            )
        )
        question = db.save(Clarification(task_id=second.id, agent_id="ops", question="which?"))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            rows = (await client.get("/api/needs-you")).json()
            assert {row["room_id"] for row in rows} == {"default", other.id}
            assert {row["kind"] for row in rows} == {"approval", "clarification"}
            assert "snapshot" not in str(rows)
            approval.status = "denied"
            question.status = "answered"
            db.save(approval)
            db.save(question)
            assert (await client.get("/api/needs-you")).json() == []


async def test_static_prefix_background_and_workflow_steps(settings):
    llm = MockLLM()
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db = app.state.db
        original = db.get(Agent, "manager").system_prompt
        room = db.get(Room, "default")
        room.system_prompt = "DYNAMIC_ONLY"
        db.save(room)
        task = await app.state.orchestrator.submit("default", "你好")
        await until(lambda: db.get(Task, task.id).status == "done")
        messages = llm.inputs[-1][1]
        assert messages[0]["content"] == original and "DYNAMIC_ONLY" not in messages[0]["content"]
        assert any("DYNAMIC_ONLY" in str(row["content"]) for row in messages[1:])
        agent = db.get(Agent, "manager")
        agent.reasoning_effort = "high"
        db.save(agent)
        assert db.get(Agent, "manager").reasoning_effort == "high"


async def test_reasoning_parameter_degrades_once(settings, agent, monkeypatch):
    client = OpenAICompatibleClient(settings)
    agent.reasoning_effort = "high"
    calls = []

    async def handle(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {"message": "unsupported reasoning_effort"}})
        body = (
            "data: "
            + json.dumps(
                {
                    "id": "x",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "mock",
                    "choices": [{"index": 0, "delta": {"content": "ok"}}],
                }
            )
            + "\n\ndata: [DONE]\n\n"
        )
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(
        client,
        "provider",
        lambda _: AsyncOpenAI(
            api_key="test",
            base_url="https://mock.invalid/v1",
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        ),
    )
    result = [chunk async for chunk in client.stream(agent, [{"role": "user", "content": "x"}], [])]
    assert result[-1].response.content == "ok"
    assert calls[0]["reasoning_effort"] == "high" and "reasoning_effort" not in calls[1]


async def test_workflow_gets_larger_step_limit_and_tools_are_sorted(settings, monkeypatch):
    from app.runtime.runner import AgentRunner

    seen = []
    original = AgentRunner.__init__

    def initialize(self, client, gateway, max_steps=24, settings=None):
        seen.append(max_steps)
        original(self, client, gateway, max_steps, settings)

    monkeypatch.setattr(AgentRunner, "__init__", initialize)
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        task = await app.state.orchestrator.submit("default", "调研三家供应商并整理报告")
        await until(lambda: app.state.db.get(Task, task.id).status == "done")
        assert seen == [settings.max_workflow_steps]
        agent = app.state.db.get(Agent, "manager")
        names = [row["function"]["name"] for row in app.state.orchestrator.gateway.schemas(agent)]
        assert names == sorted(names)
