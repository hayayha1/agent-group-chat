import asyncio
import threading
import os
from pathlib import Path

import httpx
import pytest

from app.db.models import Agent, Approval, ConversationGrant, Message, Room, Task
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.main import create_app
from app.tools.builtin import Builtins
from app.tools.gateway import ApprovalRequired, Tool, ToolGateway
from app.tools.permissions import PermissionPolicy
from app.tools.shell import ShellRunner
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


async def test_permission_modes_respect_whitelist_block_and_review(agent, gateway):
    gateway.register(Tool("run_shell", "shell", {}, lambda args, ctx: "ok", "ask"))
    agent.allowed_tools += ["run_shell"]
    agent.permission_mode = "ask_for_approval"
    with pytest.raises(ApprovalRequired):
        await gateway.execute(agent, "run_shell", {"command": "pwd"})
    agent.permission_mode = "approve_for_me"
    assert await gateway.execute(agent, "run_shell", {"command": "nvidia-smi"}) == "ok"
    for command in ["nvidia-smi; rm -rf /", "pwd && echo risk", "python script.py", "echo $(whoami)"]:
        with pytest.raises(ApprovalRequired):
            await gateway.execute(agent, "run_shell", {"command": command})
    agent.permission_mode = "full_access"
    assert await gateway.execute(agent, "run_shell", {"command": "python script.py"}) == "ok"
    gateway.tools["run_shell"].policy = "block"
    with pytest.raises(PermissionError):
        await gateway.execute(agent, "run_shell", {}, bypass_ask=True)
    with pytest.raises(PermissionError):
        await gateway.execute(agent, "not-listed", {})


async def test_conversation_grants_are_room_agent_tool_scoped_and_revocable(db, settings):
    ops = db.get(Agent, "ops")
    gateway = ToolGateway()
    gateway.register(Tool("run_shell", "shell", {}, lambda args, ctx: "ok", "ask"))
    gateway.permission_policy = PermissionPolicy(db)
    grant = db.save(ConversationGrant(room_id="default", agent_id="ops", tool_name="run_shell"))
    assert await gateway.execute(ops, "run_shell", {}, {"room_id": "default"}) == "ok"
    room = db.save(Room(name="another"))
    with pytest.raises(ApprovalRequired):
        await gateway.execute(ops, "run_shell", {}, {"room_id": room.id})
    other = db.get(Agent, "researcher")
    other.allowed_tools = [*other.allowed_tools, "run_shell"]
    db.save(other)
    with pytest.raises(ApprovalRequired):
        await gateway.execute(other, "run_shell", {}, {"room_id": "default"})
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            assert len((await client.get("/api/rooms/default/permissions")).json()) == 1
            assert (await client.delete("/api/permissions/" + grant.id)).status_code == 200
    with pytest.raises(ApprovalRequired):
        await gateway.execute(ops, "run_shell", {}, {"room_id": "default"})


async def test_conversation_approval_resumes_once_and_skips_next_same_tool(db, settings):
    class Work:
        async def stream(self, agent, messages, tools):
            ids = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
            if "plan" not in ids:
                result = LLMResponse(
                    tool_calls=[ToolCall("plan", "plan_steps", '{"steps":["执行两次命令"]}')]
                )
            elif "one" not in ids:
                result = LLMResponse(tool_calls=[ToolCall("one", "run_shell", '{"command":"echo first"}')])
            elif "two" not in ids:
                result = LLMResponse(tool_calls=[ToolCall("two", "run_shell", '{"command":"echo second"}')])
            elif "step" not in ids:
                result = LLMResponse(
                    tool_calls=[ToolCall("step", "update_step", '{"step_id":"s1","status":"done"}')]
                )
            else:
                result = LLMResponse("完成")
            yield StreamChunk(response=result)

    calls = []
    gateway = ToolGateway()
    gateway.register(
        Tool("run_shell", "shell", {}, lambda args, ctx: calls.append(args["command"]) or "ok", "ask")
    )
    orch, _ = make_orchestrator(db, settings, Work(), gateway)
    try:
        root = await orch.submit("default", "@ops 运行测试命令")
        await until(lambda: db.list(Approval))
        approval = db.list(Approval)[0]
        with pytest.raises(ValueError):
            await orch.decide(approval.id, False, "conversation")
        assert not db.list(ConversationGrant)
        await orch.decide(approval.id, True, "conversation")
        await until(lambda: db.get(Task, root.id).status == "done")
        assert calls == ["echo first", "echo second"]
        assert len(db.list(Approval)) == 1 and db.get(Approval, approval.id).scope == "conversation"
        assert len(db.list(ConversationGrant)) == 1
    finally:
        await orch.shutdown()


async def test_recalled_pending_approval_cannot_resume_or_grant(db, settings):
    client = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("p", "plan_steps", '{"steps":["执行"]}')]),
            LLMResponse(tool_calls=[ToolCall("s", "run_shell", '{"command":"echo test"}')]),
        ]
    )
    calls = []
    gateway = ToolGateway()
    gateway.register(Tool("run_shell", "shell", {}, lambda a, c: calls.append(1), "ask"))
    orch, _ = make_orchestrator(db, settings, client, gateway)
    try:
        root = await orch.submit("default", "@ops 运行测试命令")
        await until(lambda: db.list(Approval))
        approval = db.list(Approval)[0]
        message = db.list(Message, Message.task_id == root.id, Message.sender_type == "user")[0]
        await orch.recall_message(message.id)
        with pytest.raises(ValueError):
            await orch.decide(approval.id, True, "conversation")
        assert not calls and not db.list(ConversationGrant)
    finally:
        await orch.shutdown()


async def test_permission_downgrade_applies_to_an_existing_runner(db):
    agent = db.get(Agent, "ops")
    agent.permission_mode = "full_access"
    db.save(agent)
    original_agent = agent.model_copy()
    gateway = ToolGateway()
    gateway.permission_policy = PermissionPolicy(db)
    gateway.register(Tool("run_shell", "shell", {}, lambda a, c: "ok", "ask"))
    assert await gateway.execute(original_agent, "run_shell", {"command": "echo test"}) == "ok"
    agent.permission_mode = "ask_for_approval"
    db.save(agent)
    with pytest.raises(ApprovalRequired):
        await gateway.execute(original_agent, "run_shell", {"command": "echo test"})
    agent.allowed_tools = [name for name in agent.allowed_tools if name != "run_shell"]
    db.save(agent)
    with pytest.raises(PermissionError):
        await gateway.execute(original_agent, "run_shell", {}, bypass_ask=True)


async def test_file_lock_serializes_aliases_and_reads_but_not_other_files(settings, monkeypatch):
    tools = Builtins(settings, None)
    entered, release = threading.Event(), threading.Event()
    original = tools.atomic_text

    def slow_write(path, text, **kwargs):
        if path.name == "same.txt" and text == "complete-content":
            with path.open("w", encoding="utf-8") as stream:
                stream.write("partial")
                stream.flush()
                entered.set()
                assert release.wait(3)
                stream.seek(0)
                stream.truncate()
                stream.write(text)
            return len(text)
        return original(path, text, **kwargs)

    monkeypatch.setattr(tools, "atomic_text", slow_write)
    writer = asyncio.create_task(tools.write_file({"path": "same.txt", "content": "complete-content"}, {}))
    assert await asyncio.to_thread(entered.wait, 2)
    reader = asyncio.create_task(tools.read_file({"path": "folder/../same.txt"}, {}))
    other = await asyncio.wait_for(tools.write_file({"path": "other.txt", "content": "independent"}, {}), 1)
    assert other["path"] == "other.txt" and not reader.done()
    release.set()
    await writer
    assert await reader == "1| complete-content"
    assert tools.file_lock(tools.path("same.txt")) is tools.file_lock(tools.path("folder/../same.txt"))


async def test_cancelling_writer_keeps_path_locked_until_thread_finishes(settings, monkeypatch):
    tools = Builtins(settings, None)
    entered, release = threading.Event(), threading.Event()
    original = tools.atomic_text

    def slow_write(path, text, **kwargs):
        if text == "first":
            entered.set()
            assert release.wait(3)
        return original(path, text, **kwargs)

    monkeypatch.setattr(tools, "atomic_text", slow_write)
    first = asyncio.create_task(tools.write_file({"path": "same.txt", "content": "first"}, {}))
    assert await asyncio.to_thread(entered.wait, 2)
    first.cancel()
    second = asyncio.create_task(
        tools.write_file(
            {"path": "same.txt", "content": "second"},
            {"read_paths": [os.path.normcase(str(tools.path("same.txt")))]},
        )
    )
    await asyncio.sleep(0.03)
    assert not second.done()
    release.set()
    await asyncio.gather(first, return_exceptions=True)
    await second
    assert tools.path("same.txt").read_text() == "second"


def test_auto_review_resolves_programs_outside_the_writable_workspace(settings, monkeypatch, tmp_path):
    tools = Builtins(settings, None)
    trusted = tmp_path / "trusted-bin"
    trusted.mkdir()
    name = "nvidia-smi.exe" if os.name == "nt" else "nvidia-smi"
    (tools.root / name).write_text("untrusted")
    (tools.root / "nvidia-smi.bat").write_text("untrusted")
    program = trusted / name
    program.write_text("trusted")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools.root) + os.pathsep + str(trusted))
    argv = ShellRunner(settings, tools.root).readonly_argv("nvidia-smi -L")
    assert not Path(argv[0]).is_relative_to(tools.root)
    assert argv[-1] == "-L"
