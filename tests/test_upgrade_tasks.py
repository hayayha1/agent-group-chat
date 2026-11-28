import asyncio
import copy
import json
import sqlite3

import pytest

from app.db.database import Database
from app.db.models import Agent, Room, Task
from app.db.seed import seed
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


def test_legacy_database_migration_preserves_data(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
        CREATE TABLE agents (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, role VARCHAR NOT NULL,
            system_prompt VARCHAR NOT NULL, base_url VARCHAR, api_key VARCHAR, model VARCHAR,
            allowed_tools JSON, autonomy VARCHAR NOT NULL);
        CREATE TABLE rooms (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, created_at DATETIME NOT NULL);
        CREATE TABLE tasks (id VARCHAR PRIMARY KEY, room_id VARCHAR, parent_id VARCHAR, title VARCHAR,
            description VARCHAR, owner_agent VARCHAR, status VARCHAR, progress_logs JSON,
            result VARCHAR, snapshot JSON, created_at DATETIME, updated_at DATETIME);
        INSERT INTO agents VALUES ('manager','Custom','role','Custom prompt','https://example.com/v1',
            'fake-secret','custom-model','[]','report_after');
        INSERT INTO rooms VALUES ('default','My project','2026-01-01');
        INSERT INTO tasks VALUES ('old','default',NULL,'Old','task','manager','done','[]','kept',
            '{}','2026-01-01','2026-01-01');
        """)
    db = Database(f"sqlite:///{path}")
    try:
        db.init()
        db.init()
        assert db.get(Agent, "manager").api_key == "fake-secret"
        assert db.get(Agent, "manager").image_api_key is None
        assert db.get(Room, "default").compacted_summary == ""
        task = db.get(Task, "old")
        assert task.steps == [] and task.show_on_board and task.result == "kept"
        seed(db)
        seed(db)
        agent = db.get(Agent, "manager")
        assert agent.system_prompt.startswith("Custom prompt") and agent.api_key == "fake-secret"
        assert agent.allowed_tools.count("plan_steps") == 1
    finally:
        db.engine.dispose()


async def test_greeting_hidden_and_plan_promotes_checklist(db, settings):
    mock = MockLLM([LLMResponse("你好")])
    orch, events = make_orchestrator(db, settings, mock, ToolGateway())
    try:
        root = await orch.submit("default", "你好")
        await until(lambda: db.get(Task, root.id).status == "done")
        assert not db.get(Task, root.id).show_on_board
        mock.responses.extend(
            [
                LLMResponse(tool_calls=[ToolCall("p", "plan_steps", '{"steps":["分析","交付"]}')]),
                LLMResponse(tool_calls=[ToolCall("u1", "update_step", '{"step_id":"s1","status":"done"}')]),
                LLMResponse(tool_calls=[ToolCall("u2", "update_step", '{"step_id":"s2","status":"done"}')]),
                LLMResponse("完成交付"),
            ]
        )
        task = await orch.submit("default", "完成复杂任务")
        await until(lambda: db.get(Task, task.id).status == "done")
        current = db.get(Task, task.id)
        assert current.show_on_board and all(s["status"] == "done" for s in current.steps)
        transitions = [
            e["task"]["steps"]
            for _, e in events.events
            if e["type"] == "task_updated" and e["task"]["id"] == task.id and e["task"]["steps"]
        ]
        assert [s["status"] for s in transitions[0]] == ["in_progress", "pending"]
        assert any([s["status"] for s in steps] == ["done", "in_progress"] for steps in transitions)
    finally:
        await orch.shutdown()


@pytest.mark.parametrize("mention", ["@所有人你好", "@all 你好", "@ALL，你好", "@artist @researcher 你好"])
async def test_all_and_multiple_mentions_are_parallel_and_isolated(db, settings, mention):
    class Team:
        def __init__(self):
            self.inputs, self.active, self.peak = [], 0, 0

        async def stream(self, agent, messages, tools):
            self.inputs.append((agent.id, copy.deepcopy(messages)))
            self.active += 1
            self.peak = max(self.active, self.peak)
            await asyncio.sleep(0.02)
            self.active -= 1
            yield StreamChunk(response=LLMResponse(agent.id + " result"))

    mock = Team()
    orch, _ = make_orchestrator(db, settings, mock, ToolGateway())
    try:
        task = await orch.submit("default", mention)
        await until(lambda: db.get(Task, task.id).status == "done")
        children = db.list(Task, Task.parent_id == task.id)
        expected = 2 if mention.startswith("@artist") else 4
        assert len(children) == expected and mock.peak == expected
        assert all(not child.show_on_board for child in children)
        from app.db.models import Message

        replies = db.list(Message, Message.msg_type == "summary")
        assert len(replies) == expected and {m.sender_id for m in replies} == {
            c.owner_agent for c in children
        }
        assert not db.get(Task, task.id).show_on_board
        for owner, messages in mock.inputs:
            assert len(messages) == 2 and messages[-1]["content"] == "你好"
            assert "result" not in json.dumps(messages)
    finally:
        await orch.shutdown()


async def test_plan_cannot_reset_progress_or_finish_unchecked(db, settings):
    orch, _ = make_orchestrator(db, settings, MockLLM(), ToolGateway())
    task = db.save(Task(room_id="default", title="t", description="d", owner_agent="manager"))
    context = {"task_id": task.id, "agent": db.get(Agent, "manager")}
    await orch.plan_steps({"steps": ["first", "next"]}, context)
    await orch.update_step({"step_id": "s1", "status": "done"}, context)
    repeated = await orch.plan_steps({"steps": ["replacement"]}, context)
    assert repeated["steps"][0]["title"] == "first" and repeated["steps"][0]["status"] == "done"
    await orch.finish(task.id, "done", "incomplete")
    assert db.get(Task, task.id).status == "failed"
    assert db.get(Task, task.id).steps[1]["status"] == "failed"
