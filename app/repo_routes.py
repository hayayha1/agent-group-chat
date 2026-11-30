import asyncio
import os
from pathlib import Path
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.db.models import Room, Task, Approval
from app.tools.git_ops import git_status_and_diff, create_snapshot, restore_snapshot
from app.tools.scope import workspace_scope


def validate_workspace(value, settings):
    if not value:
        return ""
    if settings.shell_sandbox_mode == "docker":
        raise HTTPException(422, "Docker 模式仅支持默认工作区")
    path = Path(value).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise HTTPException(422, "绑定目录必须是已存在的本机绝对目录")
    path = path.resolve()
    if str(path).startswith("\\\\") or (
        os.name == "nt" and (":" in str(path)[2:] or os.path.isreserved(str(path)))
    ):
        raise HTTPException(422, "不能绑定网络共享或设备路径")
    return str(path)


class SnapshotBody(BaseModel):
    label: str = Field(default="手动快照", max_length=200)


class RestoreBody(BaseModel):
    snapshot_id: str = Field(pattern=r"^[a-f0-9]{32}$")


def register_repo_routes(app, db, settings, builtins, ws):
    locks = {}

    @asynccontextmanager
    async def maintenance(path):
        orchestrator = app.state.orchestrator
        async with (
            locks.setdefault(str(path), asyncio.Lock()),
            orchestrator.room_lifecycle_lock,
            AsyncExitStack() as stack,
        ):
            related = {
                r.id
                for r in db.list(Room)
                if Path(r.workspace_path or settings.workspace_dir).resolve() == path
            }
            for room_id in sorted(related):
                await stack.enter_async_context(orchestrator.submit_locks.setdefault(room_id, asyncio.Lock()))
            if any(
                t.room_id in related and t.status not in {"done", "failed", "cancelled"}
                for t in db.list(Task)
            ):
                raise HTTPException(409, "请先通过 @Agent 停止此仓库关联会话中的未完成任务")
            for key, worker in orchestrator.workers.items():
                task = db.get(Task, key)
                if not task and ":" in key:
                    approval = db.get(Approval, key.split(":", 1)[1])
                    task = db.get(Task, approval.task_id) if approval else None
                if task and task.room_id in related and not worker.done():
                    raise HTTPException(409, "任务仍在结束处理中，请稍后重试")
            orchestrator.workspace_maintenance.add(str(path))
            try:
                yield
            finally:
                orchestrator.workspace_maintenance.discard(str(path))

    def root(room_id):
        room = db.get(Room, room_id)
        if not room:
            raise HTTPException(404, "会话不存在")
        if not room.workspace_path:
            raise HTTPException(422, "请先在会话设置中绑定本地仓库")
        return Path(room.workspace_path).resolve()

    @app.get("/api/rooms/{room_id}/git")
    async def status(room_id: str):
        return await asyncio.to_thread(git_status_and_diff, root(room_id))

    @app.post("/api/rooms/{room_id}/git/snapshot")
    async def snapshot(room_id: str, body: SnapshotBody):
        path = root(room_id)
        async with maintenance(path):
            try:
                return await asyncio.to_thread(create_snapshot, path, body.label)
            except (OSError, ValueError) as exc:
                raise HTTPException(422, str(exc)) from exc

    @app.post("/api/rooms/{room_id}/git/restore")
    async def restore(room_id: str, body: RestoreBody):
        path = root(room_id)
        async with maintenance(path):
            # Restoring while an Agent writes would invalidate both checkpoints and file locks.
            related = [
                r.id for r in db.list(Room) if r.workspace_path and Path(r.workspace_path).resolve() == path
            ]
            if any(
                t.room_id in related and t.status not in {"done", "failed", "cancelled"}
                for t in db.list(Task)
            ):
                raise HTTPException(409, "请先停止此仓库关联会话中的未完成任务再回滚")
            try:
                result = await asyncio.to_thread(restore_snapshot, path, body.snapshot_id)
            except (OSError, ValueError, PermissionError) as exc:
                raise HTTPException(422, str(exc)) from exc
        await ws.broadcast(room_id, {"type": "repository_updated"})
        return result

    @app.get("/api/rooms/{room_id}/files/{path:path}")
    async def file(room_id: str, path: str):
        token = workspace_scope.set(root(room_id))
        try:
            target = builtins.path(path)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        finally:
            workspace_scope.reset(token)
        if not target.is_file():
            raise HTTPException(404, "文件不存在")
        inline = target.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        return FileResponse(
            target,
            media_type=None if inline else "application/octet-stream",
            filename=None if inline else target.name,
        )
