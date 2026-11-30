import zipfile
import asyncio

import httpx
import pytest

from app.db.models import Agent, Message, Room, Task
from app.db.seed import seed
from app.llm.types import LLMResponse, ToolCall
from app.main import create_app
from app.runtime.runner import AgentRunner
from app.runtime.loops import LoopGuard
from app.tools.builtin import Builtins
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import until


def agent_input(name="翻译员"):
    return {
        "name": name,
        "role": "翻译与解释",
        "system_prompt": "你是专业翻译员",
        "allowed_tools": ["read_file", "web_search", "plan_steps", "update_step"],
        "api_key": "not-a-real-secret",
        "model": "custom-model",
        "permission_mode": "ask_for_approval",
    }


async def test_custom_agent_room_membership_lifecycle_and_restart(settings):
    llm = MockLLM()
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as c:
            created = await c.post("/api/agents", json=agent_input())
            assert created.status_code == 201 and "not-a-real-secret" not in created.text
            custom = created.json()
            assert custom["is_custom"] and custom["has_api_key"]
            assert (await c.post("/api/agents", json=agent_input())).status_code == 422
            assert (await c.delete("/api/agents/manager")).status_code == 422
            members = [custom["id"], "researcher"]
            room = (
                await c.post(
                    "/api/rooms",
                    json={
                        "name": "小组",
                        "agent_ids": members,
                        "reply_targets": [custom["id"]],
                        "system_prompt": "每次回答都使用中文",
                    },
                )
            ).json()
            sent = await c.post(f"/api/rooms/{room['id']}/messages", json={"content": "你好"})
            task_id = sent.json()["task_id"]
            await until(lambda: app.state.db.get(Task, task_id).status == "done")
            assert app.state.db.get(Task, task_id).owner_agent == custom["id"]
            assert "每次回答都使用中文" in str(llm.inputs[-1][1])
            assert (
                await c.post(f"/api/rooms/{room['id']}/messages", json={"content": "@artist 你好"})
            ).status_code == 422
            broadcast = (
                await c.post(f"/api/rooms/{room['id']}/messages", json={"content": "@所有人 你好"})
            ).json()["task_id"]
            await until(lambda: app.state.db.get(Task, broadcast).status == "done")
            assert {t.owner_agent for t in app.state.db.list(Task, Task.parent_id == broadcast)} == set(
                members
            )
            assert (await c.delete(f"/api/agents/{custom['id']}")).status_code == 200
            assert (await c.delete(f"/api/agents/{custom['id']}")).status_code == 404
            assert custom["id"] not in [a["id"] for a in (await c.get("/api/agents")).json()]
            assert app.state.db.get(Agent, custom["id"]).api_key is None
            saved = app.state.db.get(Room, room["id"])
            assert saved.agent_ids == ["researcher"] and saved.reply_targets == ["researcher"]
            assert app.state.db.list(Message, Message.room_id == room["id"])
            seed(app.state.db)
            assert app.state.db.get(Agent, custom["id"]).archived


async def test_upload_context_download_and_wrong_room_rejected(settings):
    llm = MockLLM()
    app = create_app(settings, llm)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as c:
            upload = await c.post(
                "/api/rooms/default/attachments",
                files={"file": ("../资料.txt", "文件测试".encode(), "text/plain")},
            )
            assert upload.status_code == 201
            attachment = upload.json()
            assert attachment["name"] == "资料.txt" and "../" not in attachment["path"]
            download = await c.get(attachment["url"])
            assert (
                download.content.decode() == "文件测试"
                and "attachment" in download.headers["content-disposition"]
            )
            other = (await c.post("/api/rooms", json={"name": "其他"})).json()
            bad = await c.post(
                f"/api/rooms/{other['id']}/messages",
                json={"content": "读取", "attachment_ids": [attachment["id"]]},
            )
            assert bad.status_code == 422
            assert (
                await c.get(f"/api/rooms/{other['id']}/attachments/{attachment['id']}")
            ).status_code == 404
            sent = await c.post(
                "/api/rooms/default/messages",
                json={"content": "总结资料", "attachment_ids": [attachment["id"]]},
            )
            task_id = sent.json()["task_id"]
            await until(lambda: app.state.db.get(Task, task_id).status == "done")
            assert attachment["path"] in str(llm.inputs[-1][1])
            assert app.state.db.get(Task, task_id).intent == "work"
            message = app.state.db.list(Message, Message.task_id == task_id, Message.sender_type == "user")[0]
            assert message.attachments[0]["id"] == attachment["id"]
            from app.runtime.compaction import Compactor

            assert attachment["path"] in str(Compactor(app.state.db, settings, llm).plain("default"))
            large = await c.post(
                "/api/rooms/default/attachments", files={"file": ("large.txt", b"x" * (20 * 1024 * 1024 + 1))}
            )
            assert large.status_code == 413


async def test_search_configuration_saved_masked_and_room_can_disable(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as c:
            assert (await c.put("/api/search/config", json={"provider": "tavily"})).status_code == 422
            saved = await c.put(
                "/api/search/config", json={"provider": "tavily", "api_key": "secret-search-test"}
            )
            assert saved.status_code == 200 and "secret-search-test" not in saved.text
            repeated = await c.put("/api/search/config", json={"provider": "tavily"})
            assert repeated.status_code == 200 and repeated.json()["has_api_key"]
            assert "secret-search-test" not in (await c.get("/api/search/config")).text
            room = (await c.post("/api/rooms", json={"name": "离线", "web_search_enabled": False})).json()
            assert (
                await c.post(
                    f"/api/rooms/{room['id']}/messages", json={"content": "新闻", "web_search": True}
                )
            ).status_code == 422
            gateway = app.state.orchestrator.gateway
            with pytest.raises(PermissionError):
                await gateway.execute(
                    app.state.db.get(Agent, "researcher"),
                    "web_search",
                    {"query": "test"},
                    {"room_id": room["id"]},
                )
    restarted = create_app(settings, MockLLM())
    async with restarted.router.lifespan_context(restarted):
        assert restarted.state.settings.search_provider == "tavily"
        assert restarted.state.settings.search_api_key == "secret-search-test"


async def test_read_local_files_docx_pagination_and_write_boundary(settings, tmp_path):
    tools = Builtins(settings, None)
    local = tmp_path / "outside-workspace.txt"
    local.write_text("一二三四五六", encoding="utf-8")
    text = await tools.read_file({"path": str(local), "offset": 2, "limit": 2}, {})
    assert text.startswith("三四") and "offset 设为 4" in text
    with pytest.raises(PermissionError):
        await tools.write_file({"path": str(local), "content": "overwritten"}, {})
    docx = tmp_path / "a.docx"
    with zipfile.ZipFile(docx, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>文档正文</w:t></w:r></w:p></w:body></w:document>',
        )
    assert "文档正文" in await tools.read_file({"path": str(docx)}, {})


async def test_repeated_call_warning_stop_and_checkpoint_survival(agent, gateway):
    responses = [LLMResponse(tool_calls=[ToolCall(str(i), "echo", '{"x":1}')]) for i in range(9)]
    llm = MockLLM(responses)
    events = [event async for event in AgentRunner(llm, gateway).run_stream(agent, "测试")]
    assert len([e for e in events if e["type"] == "tool_result"]) == 5
    assert any(e["type"] == "loop_warning" for e in events)
    assert events[-1]["result"].status == "failed"
    # Checkpoints carry the existing budget across approval/service resumes.
    resumed = [e async for e in AgentRunner(MockLLM(), gateway).resume(agent, events[-1]["result"].snapshot)]
    assert resumed[-1]["result"].status == "failed" and resumed[0]["type"] == "loop_detected"
    # Warning appears only after complete tool-call/result pairing.
    for _, messages in llm.inputs:
        pending = set()
        for message in messages:
            pending.update(c["id"] for c in message.get("tool_calls", []))
            if message["role"] == "tool":
                pending.discard(message["tool_call_id"])
            if message["role"] == "user":
                assert not pending


async def test_changed_results_do_not_trigger_loop(agent, gateway):
    count = 0

    def changing(args, context):
        nonlocal count
        count += 1
        return {"value": count}

    gateway.tools["echo"].handler = changing
    llm = MockLLM(
        [*[LLMResponse(tool_calls=[ToolCall(str(i), "echo", "{}")]) for i in range(7)], LLMResponse("完成")]
    )
    events = [e async for e in AgentRunner(llm, gateway).run_stream(agent, "测试")]
    assert events[-1]["result"].status == "done" and count == 7
    assert not any(e["type"] in {"loop_warning", "loop_detected"} for e in events)


async def test_delete_running_custom_agent(settings):
    from app.llm.types import StreamChunk

    release = asyncio.Event()

    class Slow:
        async def stream(self, agent, messages, tools):
            await release.wait()
            yield StreamChunk(response=LLMResponse("不应出现"))

    app = create_app(settings, Slow())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as c:
            agent = (await c.post("/api/agents", json=agent_input())).json()
            room = (await c.post("/api/rooms", json={"name": "独立会话", "agent_ids": [agent["id"]]})).json()
            task_id = (await c.post(f"/api/rooms/{room['id']}/messages", json={"content": "你好"})).json()[
                "task_id"
            ]
            await until(lambda: app.state.db.get(Task, task_id).status == "in_progress")
            assert (await c.delete(f"/api/agents/{agent['id']}")).status_code == 200
            release.set()
            assert app.state.db.get(Task, task_id).status == "cancelled"
            assert app.state.db.get(Room, room["id"]).agent_ids == ["manager"]
            assert not app.state.db.list(Message, Message.task_id == task_id, Message.msg_type == "summary")


def test_loop_key_order_and_alternating_calls():
    first = ToolCall("one", "echo", '{"x":1,"y":2}').message()
    second = ToolCall("two", "echo", '{ "y": 2, "x": 1 }').message()
    assert LoopGuard.call_key(first) == LoopGuard.call_key(second)
    messages = []
    for i in range(10):
        call = ToolCall(str(i), "echo" if i % 2 == 0 else "danger", "{}").message()
        messages.extend(
            [
                {"role": "assistant", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": str(i), "content": '"same"'},
            ]
        )
    assert LoopGuard.blocked(messages, ToolCall("next", "echo", "{}").message())


async def test_scanned_pdf_explains_missing_text(settings, tmp_path):
    from pypdf import PdfWriter

    tools = Builtins(settings, None)
    path = tmp_path / "scan.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    with path.open("wb") as output:
        writer.write(output)
    with pytest.raises(ValueError, match="OCR"):
        await tools.read_file({"path": str(path)}, {})
