import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.models import Agent
from app.main import create_app
from app.tools.gateway import ApprovalRequired, ToolGateway
from app.tools.mcp_client import MCPClientManager, make_mcp_tool_name


class FakeMCPSession:
    def __init__(self, tools=None, call_handler=None):
        self._tools = tools or []
        self._call_handler = call_handler
        self.closed = False
        self.calls = []

    async def list_tools(self):
        return SimpleNamespace(tools=self._tools)

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self._call_handler:
            return await self._call_handler(name, arguments)
        return SimpleNamespace(
            isError=False,
            content=[SimpleNamespace(type="text", text=f"ok:{name}:{arguments}")],
            structuredContent=None,
        )


def _agent(allowed_tools, permission_mode="approve_for_me"):
    return Agent(
        id="dev",
        name="Dev",
        role="Developer",
        system_prompt="test",
        allowed_tools=allowed_tools,
        permission_mode=permission_mode,
    )


async def test_mcp_client_registers_tools_and_enforces_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("DEMO_TOKEN", "secret-123")
    cfg_path = tmp_path / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "demo-srv": {
                        "transport": "streamable_http",
                        "url": "http://localhost:9000/mcp",
                        "headers": {"Authorization": "Bearer ${DEMO_TOKEN}"},
                        "policy": "ask",
                        "tool_policies": {"ping": "allow"},
                        "enabled": True,
                    },
                    "disabled-srv": {
                        "transport": "stdio",
                        "command": "echo",
                        "enabled": False,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    seen_configs = []
    session = FakeMCPSession(
        tools=[
            SimpleNamespace(
                name="ping",
                description="Ping server",
                inputSchema={
                    "type": "object",
                    "properties": {"msg": {"type": "string"}, "count": {"type": ["integer", "null"]}},
                    "required": ["msg"],
                },
            ),
            SimpleNamespace(
                name="delete-item",
                description="Delete an item",
                inputSchema={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            ),
        ]
    )

    @asynccontextmanager
    async def factory(config):
        seen_configs.append(config)
        try:
            yield session
        finally:
            session.closed = True

    settings = Settings(mcp_config_path=cfg_path, mcp_enabled=True)
    gateway = ToolGateway()
    manager = MCPClientManager(settings, gateway, session_factory=factory)

    await manager.start()

    assert len(seen_configs) == 1
    assert seen_configs[0].headers["Authorization"] == "Bearer secret-123"

    ping_name = make_mcp_tool_name("demo-srv", "ping")
    del_name = make_mcp_tool_name("demo-srv", "delete-item")
    assert ping_name == "mcp__demo-srv__ping"
    assert del_name == "mcp__demo-srv__delete-item"
    assert ping_name in gateway.tools
    assert del_name in gateway.tools

    agent = _agent(allowed_tools=["mcp__demo-srv__*"])
    schema_names = [s["function"]["name"] for s in gateway.schemas(agent)]
    assert schema_names == [del_name, ping_name]

    # "ping" has policy="allow", should execute directly including nullable integer field
    res = await gateway.execute(agent, ping_name, {"msg": "hi", "count": None})
    assert "ok:ping:" in res

    # "delete-item" inherits policy="ask", should require approval
    with pytest.raises(ApprovalRequired):
        await gateway.execute(agent, del_name, {"id": "42"})

    # With bypass_ask=True it succeeds
    res2 = await gateway.execute(agent, del_name, {"id": "42"}, bypass_ask=True)
    assert "ok:delete-item:" in res2

    servers = {s["name"]: s for s in manager.list_servers()}
    assert servers["demo-srv"]["status"] == "connected"
    assert servers["disabled-srv"]["status"] == "disabled"

    await manager.close_all()
    assert session.closed is True
    assert ping_name not in gateway.tools
    assert del_name not in gateway.tools


async def test_mcp_client_error_and_auto_reconnect(tmp_path):
    cfg_path = tmp_path / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "flaky": {
                        "transport": "stdio",
                        "command": "fake",
                        "policy": "allow",
                        "enabled": True,
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    connect_count = 0

    @asynccontextmanager
    async def factory(config):
        nonlocal connect_count
        connect_count += 1
        attempt = connect_count

        async def call_handler(name, arguments):
            if name == "boom":
                return SimpleNamespace(
                    isError=True,
                    content=[SimpleNamespace(type="text", text="remote boom")],
                    structuredContent=None,
                )
            if attempt == 1:
                raise ConnectionError("broken pipe")
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(type="text", text="recovered")],
                structuredContent={"ok": True},
            )

        yield FakeMCPSession(
            tools=[
                SimpleNamespace(name="echo", description="echo", inputSchema=None),
                SimpleNamespace(name="boom", description="boom", inputSchema=None),
            ],
            call_handler=call_handler,
        )

    settings = Settings(mcp_config_path=cfg_path, mcp_enabled=True)
    gateway = ToolGateway()
    manager = MCPClientManager(settings, gateway, session_factory=factory)
    await manager.start()

    agent = _agent(allowed_tools=["mcp__*"])

    # Transport error triggers one reconnect and succeeds
    result = await gateway.execute(agent, "mcp__flaky__echo", {})
    assert connect_count == 2
    assert result == {"text": "recovered", "structured": {"ok": True}}

    # MCP isError=True raises RuntimeError without swallowing
    with pytest.raises(RuntimeError, match="remote boom"):
        await gateway.execute(agent, "mcp__flaky__boom", {})

    await manager.close_all()


def test_mcp_routes_and_wildcard_agent_validation(tmp_path):
    cfg_path = tmp_path / "mcp_servers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "local": {
                        "transport": "stdio",
                        "command": "nonexistent",
                        "enabled": False,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        workspace_dir=tmp_path / "workspace",
        mcp_config_path=cfg_path,
        mcp_enabled=True,
    )
    app = create_app(settings=settings)
    with TestClient(app) as client:
        resp = client.get("/api/mcp/servers")
        assert resp.status_code == 200
        servers = resp.json()["servers"]
        assert len(servers) == 1
        assert servers[0]["name"] == "local"
        assert servers[0]["status"] == "disabled"

        reload_resp = client.post("/api/mcp/servers/local/reload")
        assert reload_resp.status_code == 200
        assert reload_resp.json()["status"] == "disabled"

        missing_resp = client.post("/api/mcp/servers/missing/reload")
        assert missing_resp.status_code == 404
