from fastapi import HTTPException


def register_mcp_routes(app, mcp_manager):
    @app.get("/api/mcp/servers")
    async def list_mcp_servers():
        return {"servers": mcp_manager.list_servers()}

    @app.post("/api/mcp/servers/reload")
    async def reload_all_mcp_servers():
        servers = await mcp_manager.reload_all()
        return {"servers": servers}

    @app.post("/api/mcp/servers/{server_name}/reload")
    async def reload_mcp_server(server_name: str):
        try:
            server = await mcp_manager.reload_server(server_name)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        return server
