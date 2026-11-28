import re

import httpx
from fastapi.testclient import TestClient

from app.db.models import Task
from app.main import create_app
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import until


async def test_chat_rooms_settings_and_files(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            index = await client.get("/")
            assert index.status_code == 200
            for path in re.findall(r'(?:href|src)="(/static/[^\"]+)"', index.text):
                assert (await client.get(path)).status_code == 200, path
            assert (await client.get("/api/health")).json()["status"] == "ok"
            agents = (await client.get("/api/agents")).json()
            assert len(agents) == 4
            agent = agents[0]
            agent["api_key"] = "secret-never-return"
            response = await client.put("/api/agents/manager", json=agent)
            assert response.status_code == 200
            assert "secret-never-return" not in response.text and response.json()["has_api_key"]
            room = (await client.post("/api/rooms", json={"name": "项目二"})).json()
            response = await client.post(f"/api/rooms/{room['id']}/messages", json={"content": "hello"})
            assert response.status_code == 202
            task_id = response.json()["task_id"]
            await until(lambda: app.state.db.get(Task, task_id).status == "done")
            state = (await client.get(f"/api/rooms/{room['id']}/state")).json()
            assert len(state["messages"]) == 2
            assert "snapshot" not in str(state["tasks"])
            assert not (await client.get("/api/rooms/default/state")).json()["messages"]
            assert (
                await client.post("/api/rooms/default/messages", json={"content": "  "})
            ).status_code == 422
            assert (await client.get("/api/rooms/missing/state")).status_code == 404
            file = settings.workspace_dir / "note.html"
            file.write_text("<script>alert(1)</script>")
            response = await client.get("/api/files/note.html")
            assert response.headers["content-type"] == "application/octet-stream"
            assert "attachment" in response.headers["content-disposition"]


async def test_token_and_origin_protection(settings):
    settings.access_token = "test-access"
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            assert (await client.get("/api/agents")).status_code == 401
            assert (await client.post("/api/session", json={"token": "wrong"})).status_code == 401
            assert (await client.post("/api/session", json={"token": "test-access"})).status_code == 200
            assert (await client.get("/api/agents")).status_code == 200
            assert (
                await client.post(
                    "/api/rooms", json={"name": "bad"}, headers={"Origin": "https://evil.example"}
                )
            ).status_code == 403


def test_websocket_room_connection(settings):
    app = create_app(settings, MockLLM())
    with TestClient(app) as client:
        with client.websocket_connect("/ws/default") as websocket:
            websocket.send_text("ping")
            response = client.post("/api/rooms/default/messages", json={"content": "test"})
            assert response.status_code == 202
            event = websocket.receive_json()
            assert event["type"] == "message_created"


async def test_image_settings_do_not_expose_or_accidentally_clear_credentials(settings):
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            artist = next(a for a in (await client.get("/api/agents")).json() if a["id"] == "artist")
            artist.update(image_base_url="https://images.example.com/v1", image_api_key="image-secret-value")
            response = await client.put("/api/agents/artist", json=artist)
            assert response.status_code == 200 and response.json()["has_image_api_key"]
            assert "image-secret-value" not in response.text
            assert "image_api_key" not in response.json()
            updated = response.json()
            updated["image_api_key"] = ""
            assert (await client.put("/api/agents/artist", json=updated)).json()["has_image_api_key"]
            all_agents = await client.get("/api/agents")
            assert "image-secret-value" not in all_agents.text
            updated["clear_image_api_key"] = True
            assert not (await client.put("/api/agents/artist", json=updated)).json()["has_image_api_key"]
