from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db.models import Task
from app.llm.types import LLMResponse, StreamChunk, TokenUsage
from app.main import create_app


class CapturingLLM:
    def __init__(self):
        self.calls = []

    async def stream(self, agent, messages, tools):
        tool_names = [t["function"]["name"] for t in tools]
        self.calls.append({"agent_id": agent.id, "messages": messages, "tools": tool_names})
        text = f"[{agent.id}] 完成"
        yield StreamChunk(delta=text)
        yield StreamChunk(response=LLMResponse(content=text, usage=TokenUsage(10, 5)))


def wait_until(predicate, timeout=3.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("等待超时")


def test_default_web_search_and_user_disable_override(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'ws.db'}", workspace_dir=tmp_path / "ws")
    llm = CapturingLLM()
    app = create_app(settings, llm=llm)
    with TestClient(app) as client:
        r1 = client.post("/api/rooms/default/messages", json={"content": "帮我调研一下最新新闻"})
        assert r1.status_code == 202
        t1 = r1.json()["task_id"]
        wait_until(lambda: app.state.db.get(Task, t1).status == "done")
        assert "web_search" in llm.calls[-1]["tools"]

        r2 = client.post(
            "/api/rooms/default/messages",
            json={"content": "禁止联网搜索，直接总结本地报告 report.md"},
        )
        assert r2.status_code == 202
        t2 = r2.json()["task_id"]
        wait_until(lambda: app.state.db.get(Task, t2).status == "done")
        assert "web_search" not in llm.calls[-1]["tools"]
        assert "web_fetch" not in llm.calls[-1]["tools"]


def test_quote_task_continues_with_referenced_context(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'quote.db'}", workspace_dir=tmp_path / "ws")
    llm = CapturingLLM()
    app = create_app(settings, llm=llm)
    with TestClient(app) as client:
        r1 = client.post("/api/rooms/default/messages", json={"content": "@researcher 调研电池技术"})
        assert r1.status_code == 202
        t1 = r1.json()["task_id"]
        wait_until(lambda: app.state.db.get(Task, t1).status == "done")

        r2 = client.post(
            "/api/rooms/default/messages",
            json={"content": "补充关注固态电池成本", "reply_to_task_id": t1},
        )
        assert r2.status_code == 202
        t2 = r2.json()["task_id"]
        wait_until(lambda: app.state.db.get(Task, t2).status == "done")
        assert llm.calls[-1]["agent_id"] == "researcher"
        assert any("电池技术" in str(m.get("content", "")) for m in llm.calls[-1]["messages"])


def test_composer_settings_and_stop_ui_elements():
    html = Path("D:/projects/my-multi-agent/app/static/index.html").read_text(encoding="utf-8")
    js = Path("D:/projects/my-multi-agent/app/static/app.js").read_text(encoding="utf-8")
    for removed in ('id="mention-shortcuts"', 'id="web-search-toggle"', 'id="composer-mention"', 'id="skills-button"'):
        assert removed not in html
    for added in (
        'id="active-tasks-bar"',
        'id="quoted-task-bar"',
        'id="upload-button"',
        'data-settings-tab="general"',
        'data-settings-tab="models"',
        'data-settings-tab="skills"',
        'id="settings-skills-list"',
    ):
        assert added in html
    for fn in ("renderActiveTasksBar", "quoteTask", "cancelTaskById", "openSettings", "loadSkillsSettings"):
        assert fn in js
