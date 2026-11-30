import json
import shutil
from pathlib import Path

import httpx
import pytest
from openai import APIStatusError

from app.db.models import Clarification, Message, Room, Task
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.main import create_app
from app.runtime.runner import AgentRunner
from app.runtime.verification import receipt, verify
from app.tools.builtin import Builtins
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


async def test_parent_snapshot_is_opt_in_and_read_only(db, settings):
    room = db.get(Room, "default")
    room.compacted_summary = "shared-fact"
    db.save(room)
    db.save(Message(room_id="default", sender_type="user", content="BACKGROUND_SECRET"))
    parent = db.save(Task(room_id="default", owner_agent="manager", title="parent", description="团队任务"))
    llm = MockLLM()
    orch, _ = make_orchestrator(db, settings, llm, ToolGateway())
    try:
        await orch.dispatch(
            {
                "subtasks": [
                    {"id": "a", "agent_id": "artist", "title": "isolated", "instruction": "执行任务"},
                    {
                        "id": "b",
                        "agent_id": "researcher",
                        "title": "snapshot",
                        "instruction": "执行任务",
                        "context_mode": "snapshot",
                    },
                ]
            },
            {"task_id": parent.id, "tool_call_id": "d"},
        )
        isolated = next(messages for owner, messages in llm.inputs if owner == "artist")
        snapshot = next(messages for owner, messages in llm.inputs if owner == "researcher")
        assert len(isolated) == 3 and "BACKGROUND_SECRET" not in str(isolated)
        assert (
            len(snapshot) == 4
            and "BACKGROUND_SECRET" in snapshot[1]["content"]
            and "只读背景快照" in snapshot[1]["content"]
        )
    finally:
        await orch.shutdown()


def test_acceptance_requires_real_files_and_receipts(settings):
    tools = Builtins(settings, None)
    path = tools.path("out.json")
    path.write_text('{"ok":true}')
    criteria = [
        "file:out.json exists",
        "file:out.json non-empty",
        "file:out.json json-valid",
        "file_written:out.json",
    ]
    assert not verify(criteria, [], tools.root, tools.path)["all_hold"]
    rows = [receipt("write_file", {"path": "out.json", "content": "secret"}, {"path": "out.json"}, "w")]
    assert "content" not in rows[0]["args_summary"]
    assert verify(criteria, rows, tools.root, tools.path)["all_hold"]
    assert verify(["请确保美观"], rows, tools.root)["checks"][0]["verdict"] == "UNVERIFIED"
    assert not verify(["file:../outside exists"], rows, tools.root, tools.path)["all_hold"]
    path.write_text("bad JSON")
    assert not verify([criteria[2]], rows, tools.root)["all_hold"]


async def test_dispatch_reports_actual_receipts(db, settings):
    llm = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("w", "write_file", '{"path":"result.json","content":"{}"}')]),
            LLMResponse("完成"),
        ]
    )
    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    parent = db.save(Task(room_id="default", owner_agent="manager", title="p", description="任务"))
    try:
        result = await orch.dispatch(
            {
                "subtasks": [
                    {
                        "agent_id": "ops",
                        "title": "write",
                        "instruction": "保存文件",
                        "acceptance_criteria": ["file_written:result.json", "file:result.json json-valid"],
                    }
                ]
            },
            {"task_id": parent.id, "tool_call_id": "d"},
        )
        assert result[0]["acceptance"]["all_hold"]
        assert result[0]["executed_tools"][0]["tool"] == "write_file" and result[0]["executed_tools"][0]["ok"]
    finally:
        await orch.shutdown()


async def test_clarification_discards_parallel_tools_and_resumes_via_api(settings):
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall("wrong", "write_file", '{"path":"must-not-exist.txt","content":"bad"}'),
                    ToolCall(
                        "q",
                        "ask_clarification",
                        '{"question":"选哪个方案？","options":["A","B"],"allow_custom":false}',
                    ),
                ]
            ),
            LLMResponse(
                tool_calls=[ToolCall("right", "write_file", '{"path":"after.txt","content":"confirmed"}')]
            ),
            LLMResponse("已按选择完成"),
        ]
    )
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            task_id = (
                await client.post("/api/rooms/default/messages", json={"content": "保存文件前询问我方案"})
            ).json()["task_id"]
            await until(lambda: app.state.db.get(Task, task_id).status == "needs_you")
            question = app.state.db.list(Clarification)[0]
            assert not (settings.workspace_dir / "must-not-exist.txt").exists()
            assert len(question.snapshot["messages"][-1]["tool_calls"]) == 1
            assert (
                await client.post(f"/api/clarifications/{question.id}/answer", json={"answer": "invalid"})
            ).status_code == 422
            assert (
                await client.post(f"/api/clarifications/{question.id}/answer", json={"answer": "A"})
            ).status_code == 202
            await until(lambda: app.state.db.get(Task, task_id).status == "done")
            assert (settings.workspace_dir / "after.txt").read_text() == "confirmed"
            assert (
                await client.post(f"/api/clarifications/{question.id}/answer", json={"answer": "A"})
            ).status_code == 202
            assert len(llm.inputs) == 3


async def test_cancelled_clarification_cannot_resume(db, settings):
    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    llm = MockLLM([LLMResponse(tool_calls=[ToolCall("q", "ask_clarification", '{"question":"name?"}')])])
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    try:
        task = await orch.submit("default", "创建文件夹前询问名称")
        await until(lambda: db.get(Task, task.id).status == "needs_you")
        question = db.list(Clarification)[0]
        await orch.cancel_request(task.id)
        with pytest.raises(ValueError):
            await orch.answer_clarification(question.id, "a")
        assert db.get(Clarification, question.id).status == "cancelled"
    finally:
        await orch.shutdown()


async def test_pending_clarification_survives_restart(settings):
    first = create_app(
        settings,
        MockLLM([LLMResponse(tool_calls=[ToolCall("q", "ask_clarification", '{"question":"format?"}')])]),
    )
    async with first.router.lifespan_context(first):
        task = await first.state.orchestrator.submit("default", "创建文件之前确认格式")
        await until(lambda: first.state.db.get(Task, task.id).status == "needs_you")
        question_id = first.state.db.list(Clarification)[0].id
    llm = MockLLM([LLMResponse("已收到格式选择")])
    restarted = create_app(settings, llm)
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.db.get(Clarification, question_id).status == "pending"
        await restarted.state.orchestrator.answer_clarification(question_id, "Markdown")
        await until(lambda: restarted.state.db.get(Task, task.id).status == "done")
        assert "Markdown" in str(llm.inputs[0][1])


async def test_view_image_uses_ephemeral_blocks_not_checkpoint_base64(agent, settings):
    tools, gateway = Builtins(settings, None), ToolGateway()
    tools.register(gateway)
    agent.allowed_tools = ["view_image"]
    source = Path("app/static/avatars/classic-lilac.png")
    shutil.copyfile(source, tools.path("picture.png"))
    llm = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("img", "view_image", '{"path":"picture.png"}')]),
            LLMResponse("看到了图像"),
        ]
    )
    events = [e async for e in AgentRunner(llm, gateway, settings=settings).run_stream(agent, "看图")]
    assert "image_url" in str(llm.inputs[-1][1])
    assert "base64" not in json.dumps(events[-1]["result"].snapshot)
    with pytest.raises(PermissionError):
        await tools.view_image({"path": "../escape.png"}, {})
    with pytest.raises(ValueError):
        await tools.view_image({"path": "bad.txt"}, {})
    with tools.path("too-large.png").open("wb") as output:
        output.truncate(10 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="10MB"):
        await tools.view_image({"path": "too-large.png"}, {})


async def test_vision_400_degrades_to_explicit_text_notice(agent, settings):
    tools, gateway = Builtins(settings, None), ToolGateway()
    tools.register(gateway)
    agent.allowed_tools = ["view_image"]
    shutil.copyfile(Path("app/static/avatars/classic-lilac.png"), tools.path("picture.png"))

    class Vision:
        def __init__(self):
            self.count = 0

        async def stream(self, agent, messages, schemas):
            self.count += 1
            if self.count == 1:
                yield StreamChunk(
                    response=LLMResponse(tool_calls=[ToolCall("i", "view_image", '{"path":"picture.png"}')])
                )
            elif self.count == 2:
                raise APIStatusError(
                    "unsupported image",
                    response=httpx.Response(400, request=httpx.Request("POST", "https://mock.invalid")),
                    body={"error": "image input unsupported"},
                )
            else:
                assert "不支持视觉" in str(messages) and "image_url" not in str(messages)
                yield StreamChunk(response=LLMResponse("此模型不支持视觉，请更换模型。"))

    events = [e async for e in AgentRunner(Vision(), gateway, settings=settings).run_stream(agent, "看图")]
    assert events[-1]["result"].status == "done" and any(e["type"] == "vision_unsupported" for e in events)
