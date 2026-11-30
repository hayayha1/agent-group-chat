from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.llm.types import LLMResponse, StreamChunk, TokenUsage
from app.main import create_app


class ScriptedDMClient:
    def __init__(self):
        self.calls = []

    async def stream(self, agent, messages, tools):
        self.calls.append({"agent_id": agent.id, "messages": messages})
        text = f"[{agent.id}] 收到：{messages[-1]['content']}"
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


def test_dm_room_creation_reuse_and_context(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'dm.db'}", workspace_dir=tmp_path / "ws")
    llm = ScriptedDMClient()
    app = create_app(settings, llm=llm)
    with TestClient(app) as client:
        r1 = client.post("/api/rooms", json={"dm_agent_id": "researcher"})
        assert r1.status_code == 201
        dm = r1.json()
        assert dm["kind"] == "dm"
        assert dm["agent_ids"] == ["researcher"]
        assert dm["reply_targets"] == ["researcher"]

        # Re-opening DM for the same agent reuses the existing room.
        r2 = client.post("/api/rooms", json={"dm_agent_id": "researcher"})
        assert r2.status_code == 200
        assert r2.json()["id"] == dm["id"]

        # First message in DM goes directly to researcher without @.
        m1 = client.post(f"/api/rooms/{dm['id']}/messages", json={"content": "第一句"})
        assert m1.status_code == 202
        wait_until(lambda: len(client.get(f"/api/rooms/{dm['id']}/state").json()["messages"]) >= 2)

        # Second message in DM retains previous DM context.
        m2 = client.post(f"/api/rooms/{dm['id']}/messages", json={"content": "第二句"})
        assert m2.status_code == 202
        wait_until(lambda: len(client.get(f"/api/rooms/{dm['id']}/state").json()["messages"]) >= 4)

        state = client.get(f"/api/rooms/{dm['id']}/state").json()
        assert state["kind"] == "dm"
        assert len(llm.calls) == 2
        assert llm.calls[1]["agent_id"] == "researcher"
        assert any("第一句" in m.get("content", "") for m in llm.calls[1]["messages"])


def test_patch_room_config_and_frontend_dm_elements(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'cfg.db'}", workspace_dir=tmp_path / "ws")
    app = create_app(settings, llm=ScriptedDMClient())
    with TestClient(app) as client:
        created = client.post(
            "/api/rooms",
            json={
                "name": "初始项目",
                "agent_ids": ["manager", "researcher"],
                "reply_targets": ["manager"],
                "system_prompt": "使用中文",
                "web_search_enabled": True,
            },
        )
        assert created.status_code == 201
        room_id = created.json()["id"]

        patched = client.patch(
            f"/api/rooms/{room_id}",
            json={
                "name": "更新后项目",
                "agent_ids": ["manager", "artist"],
                "reply_targets": ["artist"],
                "system_prompt": "输出简洁结论",
                "web_search_enabled": False,
            },
        )
        assert patched.status_code == 200
        body = patched.json()
        assert body["name"] == "更新后项目"
        assert body["agent_ids"] == ["manager", "artist"]
        assert body["reply_targets"] == ["artist"]
        assert body["system_prompt"] == "输出简洁结论"
        assert body["web_search_enabled"] is False

    html = (Path("D:/projects/my-multi-agent/app/static/index.html")).read_text(encoding="utf-8")
    js = (Path("D:/projects/my-multi-agent/app/static/app.js")).read_text(encoding="utf-8")
    for token in ("dm-agent", "dm-dialog", "room-config-btn", "members-all", "members-manager"):
        assert token in html
        assert token in js
