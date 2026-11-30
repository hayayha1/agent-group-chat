import os

import pytest

from app.db.models import Agent, Approval, Message, Task
from app.db.seed import LEGACY_STEPS_GUIDANCE, seed
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.runtime.intent import IntentRouter, execution_mode, local_operation
from app.tools.builtin import Builtins
from app.tools.gateway import ToolGateway
from app.tools.shell import ShellRunner
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


@pytest.mark.parametrize(
    "instruction",
    [
        "在桌面创建三个文件夹",
        "新建文件夹 reports",
        "创建目录 a、b、c",
        "读取文件 report.txt",
        "Create a folder named reports",
    ],
)
def test_small_file_operations_are_direct_work(instruction):
    assert IntentRouter().classify(instruction).mode == "work"
    assert execution_mode(instruction) == "workflow" and local_operation(instruction)


async def test_folder_batch_one_model_call_no_search_plan_or_delegation(db, settings):
    llm = MockLLM(
        [
            LLMResponse("历史摘要"),
            LLMResponse(tool_calls=[ToolCall("mkdir", "create_directory", '{"paths":["a","b","c"]}')]),
            LLMResponse("已创建三个文件夹"),
        ]
    )
    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    manager = db.get(Agent, "manager")
    manager.permission_mode = "full_access"
    db.save(manager)
    for _ in range(25):
        db.save(Message(room_id="default", sender_type="user", content="历史背景"))
    try:
        task = await orch.submit("default", "创建三个文件夹 a、b、c", web_search=True)
        await until(lambda: db.get(Task, task.id).status == "done")
        stored = db.get(Task, task.id)
        assert stored.execution_mode == "workflow" and not stored.steps
        assert len(llm.inputs) == 3 and not db.list(Task, Task.parent_id == task.id)
        assert [row["name"] for row in stored.progress_logs if row["type"] == "tool_call"] == [
            "create_directory"
        ]
        assert "【本轮需要联网搜索】" not in stored.description
        assert all((settings.workspace_dir / name).is_dir() for name in ["a", "b", "c"])
        assert len([row for row in stored.progress_logs if row["type"] == "model_timing"]) == 2
        assert "实际运行环境" in str(llm.inputs[1][1])
    finally:
        await orch.shutdown()


async def test_missing_names_asks_immediately_without_tools(db, settings):
    llm = MockLLM([LLMResponse("三个文件夹分别叫什么名字？")])
    orch, _ = make_orchestrator(db, settings, llm, ToolGateway())
    try:
        task = await orch.submit("default", "在桌面创建三个文件夹", web_search=True)
        await until(lambda: db.get(Task, task.id).status == "done")
        assert len(llm.inputs) == 1
        assert not db.get(Task, task.id).steps
        assert "联网搜索" not in db.get(Task, task.id).description
    finally:
        await orch.shutdown()


async def test_directory_approval_resumes_without_plan_and_keeps_local_policy(db, settings):
    class Script:
        def __init__(self):
            self.inputs = []

        async def stream(self, agent, messages, tools):
            names = {t["function"]["name"] for t in tools}
            self.inputs.append(names)
            assert {"plan_steps", "dispatch_subtasks", "create_directory"} <= names
            if not any(m["role"] == "tool" for m in messages):
                yield StreamChunk(
                    response=LLMResponse(
                        tool_calls=[ToolCall("mk", "create_directory", '{"paths":["approved"]}')]
                    )
                )
            else:
                yield StreamChunk(response=LLMResponse("已完成"))

    llm = Script()
    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    try:
        task = await orch.submit("default", "创建文件夹 approved")
        await until(lambda: db.get(Task, task.id).status == "needs_you")
        assert not (settings.workspace_dir / "approved").exists()
        await orch.decide(db.list(Approval)[0].id, True)
        await until(lambda: db.get(Task, task.id).status == "done")
        assert (settings.workspace_dir / "approved").is_dir() and len(llm.inputs) == 2
    finally:
        await orch.shutdown()


async def test_native_directory_idempotency_conflicts_and_docker_scope(settings, tmp_path):
    tools = Builtins(settings, None)
    paths = [str(tmp_path / "outside" / "中文目录"), "relative"]
    first = await tools.create_directory({"paths": paths}, {})
    assert first["ok"] and all(row["status"] == "created" for row in first["directories"])
    again = await tools.create_directory({"paths": paths}, {})
    assert all(row["status"] == "already_exists" for row in again["directories"])
    existing_file = settings.workspace_dir / "conflict"
    existing_file.write_text("keep")
    with pytest.raises(FileExistsError):
        await tools.create_directory({"paths": ["not-created", "conflict"]}, {})
    assert not (settings.workspace_dir / "not-created").exists() and existing_file.read_text() == "keep"
    settings.shell_sandbox_mode = "docker"
    with pytest.raises(PermissionError):
        await tools.create_directory({"paths": [str(tmp_path / "blocked")]}, {})


async def test_user_paths_in_shell_environment_but_not_provider_secrets(settings, monkeypatch):
    monkeypatch.setenv("USERPROFILE", "C:\\Users\\test-user")
    monkeypatch.setenv("HOME", "/home/test-user")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-inherit")
    if os.name == "nt":
        command = "echo %USERPROFILE%"
    else:
        command = 'printf "%s" "$HOME"'
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    result = await ShellRunner(settings, settings.workspace_dir).run(command)
    assert "test-user" in result["output"] and "must-not-inherit" not in result["output"]


def test_seed_upgrades_only_known_guidance_and_preserves_credentials(db):
    manager = db.get(Agent, "manager")
    manager.system_prompt = "保留我的自定义角色" + LEGACY_STEPS_GUIDANCE
    manager.api_key = "keep-key"
    manager.allowed_tools = ["read_file", "write_file"]
    db.save(manager)
    seed(db)
    first = db.get(Agent, "manager")
    assert first.api_key == "keep-key" and first.system_prompt.startswith("保留我的自定义角色")
    assert LEGACY_STEPS_GUIDANCE not in first.system_prompt and "create_directory" in first.allowed_tools
    first.allowed_tools = [name for name in first.allowed_tools if name != "create_directory"]
    db.save(first)
    seed(db)
    assert "create_directory" not in db.get(Agent, "manager").allowed_tools
