import json

import pytest

from app.db.models import Task
from app.llm.types import LLMResponse, ToolCall, TokenUsage
from app.runtime.runner import AgentRunner
from app.tools.builtin import Builtins
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


async def test_read_before_write_append_and_exact_replacement(settings):
    tools = Builtins(settings, None)
    context = {"read_paths": []}
    await tools.write_file({"path": "a.txt", "content": "a\na\n"}, context)
    with pytest.raises(PermissionError):
        await tools.write_file({"path": "a.txt", "content": "no"}, context)
    with pytest.raises(PermissionError):
        await tools.str_replace({"path": "a.txt", "old_str": "a", "new_str": "b"}, context)
    await tools.read_file({"path": "a.txt"}, context)
    with pytest.raises(ValueError, match="多次"):
        await tools.str_replace({"path": "a.txt", "old_str": "a", "new_str": "b"}, context)
    result = await tools.str_replace(
        {"path": "a.txt", "old_str": "a", "new_str": "b", "replace_all": True}, context
    )
    assert result["replacements"] == 2 and "+b" in result["diff"]
    with pytest.raises(ValueError, match="未找到"):
        await tools.str_replace({"path": "a.txt", "old_str": "missing", "new_str": "b"}, context)
    await tools.write_file({"path": "a.txt", "content": "end", "append": True}, {})
    assert tools.path("a.txt").read_text() == "b\nb\nend"
    with pytest.raises(PermissionError):
        await tools.str_replace({"path": "../outside", "old_str": "x", "new_str": "y"}, context)


async def test_glob_grep_skip_dependencies_limits_and_binary(settings):
    tools = Builtins(settings, None)
    for path, content in [
        ("a.py", "one\nneedle\n"),
        ("sub/b.py", "needle\n"),
        (".git/hidden.py", "needle"),
        ("node_modules/x.py", "needle"),
    ]:
        await tools.write_file({"path": path, "content": content}, {})
    found = await tools.glob({"pattern": "**/*.py"}, {})
    assert len(found["matches"]) == 2
    matches = await tools.grep({"pattern": "needle", "glob_filter": "*.py", "max_results": 1}, {})
    assert len(matches["matches"]) == 1 and matches["truncated"]
    assert matches["matches"][0]["line"] in {1, 2}


def test_tool_budget_artifact_and_safe_call_id(tmp_path):
    state = {"pending": [ToolCall("../../unsafe", "echo", "{}").message()], "messages": []}
    AgentRunner.accept_result(state, {"large": "a" * 30000}, workspace_dir=tmp_path, max_chars=2000)
    assert (
        len(state["messages"][0]["content"]) <= 2000 and ".tool_artifacts/" in state["messages"][0]["content"]
    )
    files = list((tmp_path / ".tool_artifacts").iterdir())
    assert len(files) == 1 and json.loads(files[0].read_text()) == {"large": "a" * 30000}


async def test_runner_read_paths_survive_checkpoint(agent, settings):
    tools, gateway = Builtins(settings, None), ToolGateway()
    tools.register(gateway)
    agent.allowed_tools = ["read_file", "write_file"]
    tools.path("a.txt").write_text("old")
    llm = MockLLM(
        [LLMResponse(tool_calls=[ToolCall("r", "read_file", '{"path":"a.txt"}')]), LLMResponse("read")]
    )
    events = [e async for e in AgentRunner(llm, gateway, settings=settings).run_stream(agent, "read")]
    state = events[-1]["result"].snapshot
    assert state["read_paths"]
    state["pending"] = [ToolCall("w", "write_file", '{"path":"a.txt","content":"new"}').message()]
    result = [e async for e in AgentRunner(MockLLM(), gateway, settings=settings).resume(agent, state)]
    assert result[-1]["result"].status == "done" and tools.path("a.txt").read_text() == "new"


async def test_todo_reminder_and_waiting_blocked_finish(db, settings):
    llm = MockLLM(
        [
            LLMResponse("premature"),
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        "u", "update_step", '{"step_id":"s1","status":"waiting","reason":"等待用户资料"}'
                    )
                ]
            ),
            LLMResponse("已说明等待事项"),
        ]
    )
    orch, _ = make_orchestrator(db, settings, llm, ToolGateway())
    task = db.save(
        Task(
            room_id="default",
            owner_agent="manager",
            title="t",
            description="执行复杂任务",
            steps=[{"id": "s1", "title": "需要资料", "status": "in_progress"}],
        )
    )
    try:
        orch.start(task.id)
        await until(lambda: db.get(Task, task.id).status == "done")
        assert db.get(Task, task.id).steps[0]["status"] == "waiting"
        assert "等待用户资料" in db.get(Task, task.id).result and len(llm.inputs) == 3
        assert "未完结" in str(llm.inputs[1][1])
    finally:
        await orch.shutdown()


async def test_high_token_usage_does_not_interrupt_tools(agent, gateway, settings):
    llm = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("e", "echo", "{}")], usage=TokenUsage(150000, 100)),
            LLMResponse("finished", usage=TokenUsage(200000, 50)),
        ]
    )
    events = [e async for e in AgentRunner(llm, gateway, settings=settings).run_stream(agent, "run")]
    assert events[-1]["result"].status == "done"
    assert events[-1]["result"].snapshot["usage"]["prompt_tokens"] == 350000
    assert [e["name"] for e in events if e["type"] == "tool_result"] == ["echo"]
    assert not any(e["type"].startswith("token_budget") for e in events)


async def test_todo_reminders_are_bounded(agent, gateway, settings):
    llm = MockLLM([LLMResponse("done")] * 4)
    events = [
        e
        async for e in AgentRunner(llm, gateway, settings=settings).run_stream(
            agent, "run", context={"incomplete_steps": lambda: [{"id": "s1", "status": "pending"}]}
        )
    ]
    assert len([e for e in events if e["type"] == "todo_reminder"]) == 2
    assert len(llm.inputs) == 3


async def test_blocked_step_is_terminal_and_keeps_reason(db, settings):
    orch, _ = make_orchestrator(db, settings, MockLLM(), ToolGateway())
    task = db.save(
        Task(
            room_id="default",
            owner_agent="manager",
            title="blocked",
            description="x",
            steps=[{"id": "s1", "title": "x", "status": "blocked", "reason": "缺少依赖"}],
        )
    )
    await orch.finish(task.id, "done", "交付可用部分")
    stored = db.get(Task, task.id)
    assert stored.steps[0]["status"] == "blocked" and "缺少依赖" in stored.result
