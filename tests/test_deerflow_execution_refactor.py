"""Regression tests for DeerFlow-aligned execution: no regex tool stripping, no create_directory short-circuit, dynamic board visibility, and unattended event-driven runs."""

import json

from app.db.models import Agent, Task, Trigger
from app.llm.types import LLMResponse, ToolCall
from app.main import create_app
from app.runtime.intent import execution_mode
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import until


class RecordingLLM(MockLLM):
    def __init__(self, responses=()):
        super().__init__(responses)
        self.tool_names = []

    async def stream(self, agent, messages, tools):
        self.tool_names.append([t["function"]["name"] for t in tools])
        async for chunk in super().stream(agent, messages, tools):
            yield chunk


async def test_complex_multi_project_keeps_dispatch_tools_and_continues_after_mkdir(settings):
    prompt = (
        '@manager 我要做两个项目，在桌面创建两个工作目录放代码，'
        '按照"C:\\Users\\mwz\\Desktop\\101\\客服Agent实现方案.md"和'
        '"C:\\Users\\mwz\\Desktop\\103\\外卖系统实现方案.md"实现'
    )
    assert execution_mode(prompt) == "workflow"

    llm = RecordingLLM(
        [
            # Step 1: manager creates two workspace directories first
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        "mkdir1",
                        "create_directory",
                        json.dumps({"paths": ["proj_a", "proj_b"]}),
                    )
                ]
            ),
            # Step 2: after mkdir succeeds, manager must still get control back and be able to dispatch
            LLMResponse(
                "我将把两个项目并发分配给专职成员。",
                [
                    ToolCall(
                        "disp1",
                        "dispatch_subtasks",
                        json.dumps(
                            {
                                "subtasks": [
                                    {
                                        "id": "p1",
                                        "agent_id": "ops",
                                        "title": "实现项目 A",
                                        "instruction": "在 proj_a 中实现客服 Agent",
                                    },
                                    {
                                        "id": "p2",
                                        "agent_id": "researcher",
                                        "title": "梳理项目 B 方案",
                                        "instruction": "整理外卖系统需求与架构",
                                    },
                                ]
                            }
                        ),
                    )
                ],
            ),
            # Subagent responses
            LLMResponse("项目 A 已完成"),
            LLMResponse("项目 B 已完成"),
            # Final manager summary
            LLMResponse("两个项目均已按方案完成交付。"),
        ]
    )
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db = app.state.db
        manager = db.get(Agent, "manager")
        manager.permission_mode = "full_access"
        db.save(manager)

        root = await app.state.orchestrator.submit("default", prompt)
        await until(lambda: db.get(Task, root.id).status == "done")

        # Manager had full planning and delegation tools available on step 1
        first_tools = set(llm.tool_names[0])
        assert {"plan_steps", "update_step", "dispatch_subtasks", "create_directory"} <= first_tools

        # Directories were created AND execution continued to dispatch subtasks
        assert (settings.workspace_dir / "proj_a").is_dir()
        assert (settings.workspace_dir / "proj_b").is_dir()
        children = db.list(Task, Task.parent_id == root.id)
        assert len(children) == 2
        assert all(child.show_on_board for child in children)
        assert db.get(Task, root.id).show_on_board is True
        assert "两个项目均已按方案完成交付" in (db.get(Task, root.id).result or "")


async def test_unattended_trigger_does_not_deadlock_on_ask_clarification(settings):
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        "clarify1",
                        "ask_clarification",
                        json.dumps({"question": "要使用哪个目录名？", "options": ["a", "b"]}),
                    )
                ]
            ),
            LLMResponse("已采用默认配置完成后台巡检并汇报。"),
        ]
    )
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db = app.state.db
        trigger = db.save(
            Trigger(
                room_id="default",
                name="nightly-audit",
                kind="cron",
                interval_seconds=3600,
                prompt_template="巡检仓库并生成报告",
                quiet_if_ok=False,
            )
        )
        task = await app.state.scheduler.fire(trigger.id)
        await until(lambda: db.get(Task, task.id).status == "done")
        # Triggered run did NOT hang in needs_you and completed autonomously
        assert db.get(Task, task.id).status == "done"
        assert "无人值守" in str(llm.inputs[0][1])
        assert "已采用默认配置完成后台巡检并汇报" in (db.get(Task, task.id).result or "")


async def test_explicit_greeting_stays_lightweight_chat_without_board_card(settings):
    llm = RecordingLLM([LLMResponse("你好！有什么我可以帮你的？")])
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        db = app.state.db
        task = await app.state.orchestrator.submit("default", "你好")
        await until(lambda: db.get(Task, task.id).status == "done")
        saved = db.get(Task, task.id)
        assert saved.intent == "chat"
        assert saved.show_on_board is False
        assert llm.tool_names[0] == []
