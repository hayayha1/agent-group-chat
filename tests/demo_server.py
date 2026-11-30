"""Local browser-test fixture. No model requests or real shell execution."""

from pathlib import Path
import asyncio
import json
import re

from app.config import Settings
from app.main import create_app
from tests.test_orchestrator_isolation import TeamLLM
from app.llm.types import LLMResponse, StreamChunk, ToolCall


class UpgradeDemoLLM(TeamLLM):
    async def stream(self, agent, messages, tools):
        text = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        if "__next_quiet__" in text:
            yield StreamChunk(response=LLMResponse("[NO_ACTION] 巡检正常"))
            return
        if "__next_skill__" in text:
            yield StreamChunk(response=LLMResponse("技能使用完成"))
            return
        if "__upgrade_" in text:
            completed = {m.get("tool_call_id") for m in messages if m["role"] == "tool"}
            if "__upgrade_clarify__" in text and "upgrade-question" not in completed:
                response = LLMResponse(
                    tool_calls=[
                        ToolCall(
                            "upgrade-question",
                            "ask_clarification",
                            json.dumps(
                                {
                                    "question": "选择交付格式",
                                    "options": ["Markdown", "JSON"],
                                    "allow_custom": True,
                                }
                            ),
                        )
                    ]
                )
            elif "__upgrade_terminal__" in text and "upgrade-shell" not in completed:
                response = LLMResponse(
                    tool_calls=[ToolCall("upgrade-shell", "run_shell", '{"command":"mock streaming"}')]
                )
            elif "__upgrade_diff__" in text and "upgrade-read" not in completed:
                response = LLMResponse(
                    tool_calls=[ToolCall("upgrade-read", "read_file", '{"path":"upgrade-diff.txt"}')]
                )
            elif "__upgrade_diff__" in text and "upgrade-replace" not in completed:
                response = LLMResponse(
                    tool_calls=[
                        ToolCall(
                            "upgrade-replace",
                            "str_replace",
                            json.dumps(
                                {
                                    "path": "upgrade-diff.txt",
                                    "old_str": "before",
                                    "new_str": "<img src=x onerror=alert(1)>after",
                                }
                            ),
                        )
                    ]
                )
            elif "__upgrade_stop__" in text:
                await asyncio.sleep(30)
                response = LLMResponse("不应该到达")
            else:
                response = LLMResponse("升级功能已完成")
            yield StreamChunk(response=response)
            return
        if "【用户附件" in text or "【本轮需要联网搜索】" in text:
            schemas = {tool["function"]["name"] for tool in tools}
            completed = {m["tool_call_id"] for m in messages if m["role"] == "tool"}
            reading = "【用户附件" in text
            if "plan_steps" in schemas and "input-plan" not in completed:
                response = LLMResponse(
                    tool_calls=[ToolCall("input-plan", "plan_steps", '{"steps":["读取资料并回答"]}')]
                )
            elif "input-tool" not in completed:
                name = "read_file" if reading else "web_search"
                args = (
                    {"path": re.search(r'"path":\s*"([^"]+)"', text)[1]} if reading else {"query": "测试新闻"}
                )
                response = LLMResponse(tool_calls=[ToolCall("input-tool", name, json.dumps(args))])
            elif "update_step" in schemas and "input-finish" not in completed:
                response = LLMResponse(
                    tool_calls=[ToolCall("input-finish", "update_step", '{"step_id":"s1","status":"done"}')]
                )
            else:
                value = next(m["content"] for m in messages if m.get("tool_call_id") == "input-tool")
                response = LLMResponse(
                    "附件摘要：" + json.loads(value)
                    if reading
                    else "搜索完成：[来源](https://example.com/source)"
                )
            yield StreamChunk(delta=response.content)
            yield StreamChunk(response=response)
            return
        if "__math_render_smoke__" in text:
            result = Path("tests/fixtures/math-answer.md").read_text(encoding="utf-8")
            for start in range(0, len(result), 24):
                yield StreamChunk(delta=result[start : start + 24])
                await asyncio.sleep(0.025)
            yield StreamChunk(response=LLMResponse(result))
            return
        if "\n".join(str(m.get("content", "")) for m in messages if m["role"] != "tool").startswith(
            "你负责压缩历史对话"
        ):
            yield StreamChunk(response=LLMResponse("保留项目目标、用户约定与已完成的测试任务。"))
            return
        if (
            agent.id == "manager"
            and text in {"你好", "并发 A", "并发 B"}
            and "【被直接点名】"
            not in "\n".join(str(m.get("content", "")) for m in messages if m["role"] != "tool")
        ):
            result = "你好" if text == "你好" else text + "：完成"
            yield StreamChunk(delta=result[:4])
            await asyncio.sleep(2 if text.startswith("并发") else 0.05)
            yield StreamChunk(delta=result[4:])
            yield StreamChunk(response=LLMResponse(result))
            return
        if "【本轮为直接对话】" in "\n".join(
            str(m.get("content", "")) for m in messages if m["role"] != "tool"
        ):
            result = (
                (
                    "RAG 是检索增强生成。\n先检索相关资料，再结合资料生成回答。\n"
                    "例如：先找出产品手册中的内容，再回答产品问题。\n"
                    "它可以补充模型的外部知识，但仍需核查资料质量。\n" * 3
                )
                if "rag" in text.lower()
                else agent.name + "：你好，我会以自己的身份回答。"
            )
            yield StreamChunk(delta=result[:8])
            await asyncio.sleep(0.2)
            yield StreamChunk(delta=result[8:])
            yield StreamChunk(response=LLMResponse(result))
            return
        if (
            agent.id != "manager"
            or "【被直接点名】"
            in "\n".join(str(m.get("content", "")) for m in messages if m["role"] != "tool")
        ) and "当前任务已预设步骤" not in "\n".join(
            str(m.get("content", "")) for m in messages if m["role"] != "tool"
        ):
            await asyncio.sleep(0.15)
            results = [m for m in messages if m["role"] == "tool"]
            ids = {m["tool_call_id"] for m in results}
            if "plan" not in ids:
                response = LLMResponse(
                    tool_calls=[
                        ToolCall("plan", "plan_steps", json.dumps({"steps": ["确认任务", "完成交付"]}))
                    ]
                )
            elif "first" not in ids:
                response = LLMResponse(
                    tool_calls=[ToolCall("first", "update_step", '{"step_id":"s1","status":"done"}')]
                )
            elif "last" not in ids:
                response = LLMResponse(
                    tool_calls=[ToolCall("last", "update_step", '{"step_id":"s2","status":"done"}')]
                )
            else:
                response = LLMResponse(agent.id + "-result")
            yield StreamChunk(response=response)
            return
        async for event in super().stream(agent, messages, tools):
            yield event


app = create_app(
    Settings(
        _env_file=None,
        database_url="sqlite:///data/browser-test.db",
        workspace_dir=Path("data/browser-workspace"),
        keep_recent_messages=2,
    ),
    UpgradeDemoLLM(),
)


async def mock_shell(args, context):
    if args["command"] != "mock streaming":
        return "Mock GPU: 8 GiB available"
    chunks = ["开始执行\n", "<script>alert(1)</script>\n", "完成\n"]
    for chunk in chunks:
        if context.get("on_output"):
            await context["on_output"](chunk)
        await asyncio.sleep(0.4)
    return {"exit_code": 0, "output": "".join(chunks)}


app.state.orchestrator.gateway.tools["run_shell"].handler = mock_shell
app.state.orchestrator.gateway.tools["web_search"].handler = lambda args, context: {
    "provider": "mock",
    "results": [{"title": "测试来源", "url": "https://example.com/source", "content": "测试新闻"}],
}
