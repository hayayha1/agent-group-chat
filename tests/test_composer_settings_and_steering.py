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


def test_room_permission_modes_and_composer_selector(tmp_path):
    from app.db.models import Agent
    from app.tools.gateway import Tool
    from app.tools.permissions import PermissionPolicy

    settings = Settings(database_url=f"sqlite:///{tmp_path / 'perm.db'}", workspace_dir=tmp_path / "ws")
    app = create_app(settings, llm=CapturingLLM())
    with TestClient(app) as client:
        db = app.state.db
        policy = PermissionPolicy(db)
        ops = db.get(Agent, "ops")
        read_tool = Tool("read_file", "read", {}, lambda a, c: "ok", "allow")
        shell_tool = Tool("run_shell", "shell", {}, lambda a, c: "ok", "ask")
        plan_tool = Tool("plan_steps", "plan", {}, lambda a, c: "ok", "allow")
        ctx = {"room_id": "default"}

        # 1. ask_for_approval: asks for every business tool, skips meta tools
        res = client.patch("/api/rooms/default", json={"permission_mode": "ask_for_approval"})
        assert res.status_code == 200 and res.json()["permission_mode"] == "ask_for_approval"
        assert client.get("/api/rooms/default/state").json()["permission_mode"] == "ask_for_approval"
        assert policy.requires_approval(ops, read_tool, {}, ctx) is True
        assert policy.requires_approval(ops, shell_tool, {"command": "pwd"}, ctx) is True
        assert policy.requires_approval(ops, plan_tool, {}, ctx) is False

        # 2. approve_for_me: allows safe/readonly, asks for high-risk
        res = client.patch("/api/rooms/default", json={"permission_mode": "approve_for_me"})
        assert res.status_code == 200 and res.json()["permission_mode"] == "approve_for_me"
        assert policy.requires_approval(ops, read_tool, {}, ctx) is False
        assert policy.requires_approval(ops, shell_tool, {"command": "pwd"}, ctx) is False
        assert policy.requires_approval(ops, shell_tool, {"command": "python app.py"}, ctx) is True

        # 3. full_access: opens all allowed permissions without asking
        res = client.patch("/api/rooms/default", json={"permission_mode": "full_access"})
        assert res.status_code == 200 and res.json()["permission_mode"] == "full_access"
        assert policy.requires_approval(ops, read_tool, {}, ctx) is False
        assert policy.requires_approval(ops, shell_tool, {"command": "python app.py"}, ctx) is False

    html = Path("D:/projects/my-multi-agent/app/static/index.html").read_text(encoding="utf-8")
    for marker in ('id="perm-button"', 'id="perm-pop"', "请求批准", "帮我批准", "完全访问"):
        assert marker in html
