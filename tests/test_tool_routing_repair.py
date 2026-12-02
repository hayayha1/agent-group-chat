import json
import socket

import httpx
import pytest

from app.db.models import Agent, Task
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.runtime.intent import IntentRouter, local_operation
from app.tools.builtin import Builtins
from app.tools.gateway import ApprovalRequired, ToolGateway
from app.tools.search import SearchClient
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


@pytest.mark.parametrize(
    "instruction",
    [
        "课表导出一个csv放在101，另我要做一个ai互动剧本游戏，帮我去github上找类似的项目",
        "帮我找github上类似的项目",
        "导出CSV",
        "转换课表为Excel",
        "Export timetable as CSV",
        "Find similar GitHub projects",
    ],
)
def test_export_and_repository_lookup_are_work(instruction):
    assert IntentRouter().classify(instruction).mode == "work"


def test_mixed_export_and_github_lookup_retains_network_but_plain_csv_is_local():
    assert local_operation("课表导出CSV放在101")
    assert not local_operation("课表导出CSV放在101，另外帮我去Github上找类似的项目")


async def test_composite_request_keeps_real_tool_catalog(db, settings):
    class Check:
        async def stream(self, agent, messages, tools):
            assert {"dispatch_subtasks", "write_file", "write_local_file", "web_search"} <= {
                tool["function"]["name"] for tool in tools
            }
            yield StreamChunk(response=LLMResponse("正在处理真实操作"))

    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    orch, _ = make_orchestrator(db, settings, Check(), gateway)
    try:
        task = await orch.submit(
            "default", "课表导出一个csv放在101，另我要做一个ai互动剧本游戏，帮我去github上找类似的项目"
        )
        await until(lambda: db.get(Task, task.id).status == "done")
        assert db.get(Task, task.id).intent == "work" and db.get(Task, task.id).execution_mode == "workflow"
    finally:
        await orch.shutdown()


async def test_workflow_tools_are_not_rejected_for_missing_optional_plan(db, settings):
    from app.tools.gateway import Tool

    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    gateway.tools["web_search"] = Tool(
        "web_search", "search", {"type": "object"}, lambda args, ctx: {"results": []}
    )
    llm = MockLLM(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall("write", "write_file", '{"path":"output/test.csv","content":"day,course"}'),
                    ToolCall("search", "web_search", '{"query":"github projects"}'),
                ]
            ),
            LLMResponse("已导出并检索"),
        ]
    )
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    try:
        task = await orch.submit("default", "导出csv，另外帮我搜索GitHub项目")
        await until(lambda: db.get(Task, task.id).status == "done")
        logs = db.get(Task, task.id).progress_logs
        assert (settings.workspace_dir / "output/test.csv").is_file()
        assert not any(e.get("result", {}).get("error") for e in logs if e["type"] == "tool_result")
    finally:
        await orch.shutdown()


async def test_folder_names_reply_inherits_unfinished_request(db, settings):
    llm = MockLLM(
        [
            LLMResponse("请告诉我三个文件夹的名称，分别叫什么名字？"),
            LLMResponse(tool_calls=[ToolCall("mk", "create_directory", '{"paths":["101","102","103"]}')]),
        ]
    )
    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    agent = db.get(Agent, "manager")
    agent.permission_mode = "full_access"
    db.save(agent)
    try:
        first = await orch.submit("default", "在工作区创建三个文件夹")
        await until(lambda: db.get(Task, first.id).status == "done")
        follow = await orch.submit("default", "101,102,103")
        await until(lambda: db.get(Task, follow.id).status == "done")
        assert db.get(Task, follow.id).intent == "work"
        assert all((settings.workspace_dir / name).is_dir() for name in ["101", "102", "103"])
        assert not any(
            e.get("result", {}).get("error")
            for e in db.get(Task, follow.id).progress_logs
            if e["type"] == "tool_result"
        )
    finally:
        await orch.shutdown()


async def test_unknown_phrase_does_not_disable_authorized_business_tools(db, settings):
    llm = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("mk", "create_directory", '{"paths":["fallback"]}')]),
            LLMResponse("完成"),
        ]
    )
    gateway = ToolGateway()
    Builtins(settings, None).register(gateway)
    orch, _ = make_orchestrator(db, settings, llm, gateway)
    agent = db.get(Agent, "manager")
    agent.permission_mode = "full_access"
    db.save(agent)
    try:
        task = await orch.submit("default", "按之前说的弄一个")
        await until(lambda: db.get(Task, task.id).status == "done")
        assert (settings.workspace_dir / "fallback").is_dir()
    finally:
        await orch.shutdown()


async def test_local_csv_requires_approval_and_writes_exact_bom_bytes(db, settings, tmp_path):
    gateway = ToolGateway()
    tools = Builtins(settings, None)
    tools.register(gateway)
    agent = db.get(Agent, "manager")
    target = tmp_path / "课表.csv"
    args = {"path": str(target), "content": "星期,课程\r\n周一,数学\r\n", "encoding": "utf-8-sig"}
    with pytest.raises(ApprovalRequired):
        await gateway.execute(agent, "write_local_file", args)
    assert not target.exists()
    result = await gateway.execute(agent, "write_local_file", args, bypass_ask=True)
    assert result["verified"] and target.read_bytes() == args["content"].encode("utf-8-sig")
    with pytest.raises(PermissionError):
        await tools.write_file({"path": str(target), "content": "unsafe"}, {})
    settings.shell_sandbox_mode = "docker"
    with pytest.raises(PermissionError):
        await tools.write_local_file(args, {})


async def test_tavily_extract_payload_and_bounds(settings):
    settings.search_provider, settings.search_api_key = "tavily", "fake-test-key"

    async def handle(request):
        assert request.url == "https://api.tavily.com/extract"
        assert request.headers["authorization"] == "Bearer fake-test-key"
        assert json.loads(request.content)["urls"] == ["https://github.com/example/project"]
        return httpx.Response(
            200, json={"results": [{"url": "https://github.com/example/project", "raw_content": "x" * 50000}]}
        )

    search = SearchClient(settings, lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    result = await search.extract("https://github.com/example/project")
    assert result["provider"] == "tavily" and len(result["content"]) == 12000


async def test_tavily_fake_dns_uses_remote_extract_but_private_addresses_stay_blocked(settings, monkeypatch):
    settings.search_provider, settings.search_api_key = "tavily", "fake-test-key"
    tools = Builtins(settings, None)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.2", port))],
    )
    called = []

    async def extract(self, url):
        called.append(url)
        return {"url": url, "content": "public article", "provider": "tavily"}

    monkeypatch.setattr(SearchClient, "extract", extract)
    assert (await tools.web_fetch({"url": "https://github.com/example/project"}, {}))["provider"] == "tavily"
    with pytest.raises(PermissionError):
        await tools.public_url("https://github.com/example/project")
    for url in ["http://198.18.0.2", "http://localhost", "http://localhost.", "http://service.local"]:
        with pytest.raises(PermissionError):
            await tools.web_fetch({"url": url}, {})
    assert called == ["https://github.com/example/project"]
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))],
    )
    with pytest.raises(PermissionError):
        await tools.web_fetch({"url": "https://github.com/example/project"}, {})
