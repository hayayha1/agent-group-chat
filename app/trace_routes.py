"""REST endpoints for end-to-end execution traces and audit logs."""

from fastapi import HTTPException


def register_trace_routes(app, tracer):
    @app.get("/api/traces")
    async def list_traces(room_id: str | None = None, limit: int = 40):
        return tracer.list_traces(room_id=room_id, limit=limit)

    @app.get("/api/traces/{trace_id}")
    async def get_trace(trace_id: str):
        data = tracer.get_trace(trace_id)
        if not data:
            raise HTTPException(404, "追踪记录不存在")
        return data

    @app.get("/api/audit")
    async def list_audit(
        room_id: str | None = None,
        kind: str | None = None,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ):
        return tracer.list_audit(
            room_id=room_id,
            kind=kind or None,
            agent_id=agent_id or None,
            status=status or None,
            limit=limit,
        )
