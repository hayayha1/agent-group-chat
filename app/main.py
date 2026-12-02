import asyncio
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4
from contextlib import AsyncExitStack
from urllib.parse import urlparse
from typing import Literal

from fastapi import FastAPI, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel import Session

from app.config import Settings
from app.db.models import Clarification
from app.db.database import Database
from app.db.models import (
    Agent,
    AppSetting,
    Approval,
    Attachment,
    ConversationGrant,
    Memory,
    Message,
    Room,
    Task,
)
from app.db.seed import seed
from app.llm.client import OpenAICompatibleClient
from app.runtime.orchestrator import Orchestrator, RoomBusy
from app.tools.builtin import Builtins
from app.tools.gateway import ToolGateway
from app.tools.mcp_client import MCPClientManager
from app.tools.orchestrator_tools import register_dispatch
from app.ws.manager import ConnectionManager


class ChatInput(BaseModel):
    content: str = Field(default="", max_length=30000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=10)
    web_search: bool | None = None
    reply_to_task_id: str | None = None

    @field_validator("content")
    @classmethod
    def clean_content(cls, value):
        return value.strip()

    @model_validator(mode="after")
    def meaningful(self):
        if not self.content and not self.attachment_ids:
            raise ValueError("消息不能为空")
        return self


class Decision(BaseModel):
    approved: bool
    scope: Literal["once", "conversation"] = "once"


class PauseInput(BaseModel):
    reason: str = Field(default="用户手动暂停", max_length=500)


class ResumeInput(BaseModel):
    instruction: str | None = Field(default=None, max_length=30000)
    extra_steps: int = Field(default=12, ge=1, le=50)
    force_replay_in_flight: bool = False


class TaskEventInput(BaseModel):
    payload: dict | list | str | int | float | bool | None = None
    source: str = Field(default="webhook", max_length=60)
    room_id: str | None = None


class MessageEdit(ChatInput):
    revision: int | None = Field(default=None, ge=0)


class MessageRecall(BaseModel):
    revision: int | None = Field(default=None, ge=0)


class RoomInput(BaseModel):
    workspace_path: str = Field(default="", max_length=4096)
    name: str | None = Field(default=None, max_length=80)
    kind: str = "group"
    dm_agent_id: str | None = None
    agent_ids: list[str] | None = Field(default=None, min_length=1, max_length=50)
    reply_targets: list[str] | None = Field(default=None, min_length=1, max_length=50)
    system_prompt: str = Field(default="", max_length=10000)
    web_search_enabled: bool = True
    permission_mode: Literal["ask_for_approval", "approve_for_me", "full_access"] | None = None

    @field_validator("kind")
    @classmethod
    def room_kind(cls, value):
        if value not in {"group", "dm"}:
            raise ValueError("会话类型必须是 group 或 dm")
        return value

    @field_validator("name")
    @classmethod
    def room_name(cls, value):
        if value is None:
            return None
        if not value.strip():
            raise ValueError("项目名称不能为空")
        return value.strip()


class RoomUpdateInput(BaseModel):
    workspace_path: str | None = Field(default=None, max_length=4096)
    name: str | None = Field(default=None, min_length=1, max_length=80)
    agent_ids: list[str] | None = Field(default=None, min_length=1, max_length=50)
    reply_targets: list[str] | None = Field(default=None, min_length=1, max_length=50)
    system_prompt: str | None = Field(default=None, max_length=10000)
    web_search_enabled: bool | None = None
    permission_mode: Literal["ask_for_approval", "approve_for_me", "full_access"] | None = None

    @field_validator("name")
    @classmethod
    def room_name(cls, value):
        if value is None:
            return None
        if not value.strip():
            raise ValueError("项目名称不能为空")
        return value.strip()


class AgentInput(BaseModel):
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None
    avatar_key: str | None = Field(default=None, max_length=32)
    bubble_color: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")

    @field_validator("avatar_key")
    @classmethod
    def valid_avatar(cls, value):
        if value is None:
            return value
        if value in {"classic-lilac", "curly-pink", "leafy-mint", "bulb-sky"}:
            return value
        if not value.strip() or len(value) > 16 or any(ord(c) < 32 or c in "<>/\\" for c in value):
            raise ValueError("请选择内置头像或输入简短的文字、Emoji 标识")
        return value

    @field_validator("bubble_color")
    @classmethod
    def valid_color(cls, value):
        if value is None:
            return value
        value = value.lower()
        if value not in {
            "#ece4ff",
            "#ffe2ef",
            "#d9f8ec",
            "#e0ecff",
            "#fff3d9",
            "#f0f1f5",
            "#fde8e9",
            "#e6f4ea",
        }:
            raise ValueError("请选择预设的安全配色")
        return value

    name: str = Field(min_length=1, max_length=60)
    role: str = Field(max_length=500)
    system_prompt: str = Field(min_length=1, max_length=20000)
    base_url: str | None = None
    api_key: str | None = None
    clear_api_key: bool = False
    model: str | None = None
    image_model: str | None = None
    image_base_url: str | None = None
    image_api_key: str | None = None
    clear_image_api_key: bool = False
    allowed_tools: list[str]
    autonomy: str = "report_after"
    permission_mode: Literal["ask_for_approval", "approve_for_me", "full_access"] | None = None

    @field_validator("name", "system_prompt")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("名称和角色指令不能为空")
        return value.strip()

    @field_validator("base_url", "image_base_url")
    @classmethod
    def valid_url(cls, value):
        if value:
            parsed = urlparse(value)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                raise ValueError("API 地址必须是有效的 HTTP(S) 地址，密钥请填写在密钥栏")
        return value or None


class Login(BaseModel):
    token: str


class SearchInput(BaseModel):
    provider: Literal["bing_rss", "tavily", "serper", "searxng"]
    api_key: str | None = None
    clear_api_key: bool = False
    searxng_url: str = ""


class ClarificationAnswer(BaseModel):
    answer: str = Field(min_length=1, max_length=8000)


def create_app(settings=None, llm=None):
    settings = settings or Settings()
    db = Database(settings.database_url)
    ws = ConnectionManager()
    client = llm or OpenAICompatibleClient(settings)
    gateway = ToolGateway()
    builtins = Builtins(settings, client, db)
    builtins.register(gateway)
    mcp_manager = MCPClientManager(settings, gateway)
    orchestrator = Orchestrator(db, settings, client, gateway, ws)
    register_dispatch(gateway, orchestrator)
    from app.runtime.triggers import TriggerScheduler

    scheduler = TriggerScheduler(db, orchestrator, settings)

    @asynccontextmanager
    async def lifespan(app):
        db.init()
        seed(db)
        saved_search = db.get(AppSetting, "search")
        if saved_search:
            settings.search_provider = saved_search.value["provider"]
            settings.search_api_key = saved_search.value.get("api_key", "")
            settings.searxng_url = saved_search.value.get("searxng_url", "")
        await mcp_manager.start()
        await orchestrator.recover()
        scheduler.start()
        try:
            yield
        finally:
            await scheduler.shutdown()
            await orchestrator.shutdown()
            await mcp_manager.close_all()
            if hasattr(client, "aclose"):
                await client.aclose()
            db.engine.dispose()

    app = FastAPI(title="Multi-Agent 工作台", lifespan=lifespan)
    app.state.orchestrator = orchestrator
    app.state.db = db
    app.state.settings = settings
    app.state.scheduler = scheduler
    app.state.mcp_manager = mcp_manager

    def trusted_origin(origin, host):
        if not origin:
            return True
        parsed = urlparse(origin)
        return parsed.netloc == host or origin in settings.allowed_origins.split(",")

    def authorized(headers, cookies):
        if not settings.access_token:
            return True
        supplied = headers.get("authorization", "").removeprefix("Bearer ") or cookies.get(
            "workbench_token", ""
        )
        return hmac.compare_digest(supplied, settings.access_token)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            if not trusted_origin(request.headers.get("origin"), request.headers.get("host")):
                return JSONResponse({"detail": "请求来源不允许"}, status_code=403)
            if (
                not request.url.path.startswith("/api/hooks/")
                and request.url.path not in {"/api/health", "/api/session"}
                and not authorized(request.headers, request.cookies)
            ):
                return JSONResponse({"detail": "请输入访问口令"}, status_code=401)
            if (
                not settings.access_token
                and not request.url.path.startswith("/api/hooks/")
                and request.client
                and request.client.host not in {"127.0.0.1", "::1", "testclient"}
            ):
                return JSONResponse({"detail": "远程访问前请设置 ACCESS_TOKEN"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
            "img-src 'self' https: data: blob:; connect-src 'self'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def room_or_404(room_id):
        room = db.get(Room, room_id)
        if not room:
            raise HTTPException(404, "房间不存在")
        return room

    def public_agent(agent):
        return {
            **agent.model_dump(exclude={"api_key", "image_api_key"}),
            "has_api_key": bool(agent.api_key),
            "has_image_api_key": bool(agent.image_api_key),
            "effective_model": agent.model or settings.openai_model,
        }

    @app.get("/api/health")
    async def health():
        return {"status": "ok", "auth_required": bool(settings.access_token)}

    @app.post("/api/session")
    async def login(body: Login, request: Request):
        if settings.access_token and not hmac.compare_digest(body.token, settings.access_token):
            raise HTTPException(401, "口令错误")
        response = JSONResponse({"ok": True})
        response.set_cookie(
            "workbench_token",
            body.token,
            httponly=True,
            samesite="strict",
            secure=request.url.scheme == "https",
            max_age=86400,
        )
        return response

    @app.get("/api/config")
    async def config():
        return {
            "base_url": settings.openai_base_url,
            "model": settings.openai_model,
            "image_model": settings.image_model,
            "has_api_key": bool(settings.openai_api_key),
            "image_provider": settings.image_provider,
            "search_provider": settings.search_provider,
            "shell_sandbox_mode": settings.shell_sandbox_mode,
            "max_concurrent_room_runs": settings.max_concurrent_room_runs,
            "tools": [
                {"name": t.name, "description": t.description, "policy": t.policy}
                for t in gateway.tools.values()
            ],
        }

    @app.get("/api/agents")
    async def agents():
        return [public_agent(a) for a in db.list(Agent) if not a.archived]

    @app.post("/api/agents", status_code=201)
    async def create_agent(body: AgentInput):
        if len([a for a in db.list(Agent) if not a.archived]) >= 50:
            raise HTTPException(422, "最多创建 50 位 Agent")
        if any(a.name.casefold() == body.name.casefold() for a in db.list(Agent) if not a.archived):
            raise HTTPException(422, "Agent 名称已存在")
        validate_agent_tools("custom", body)
        from app.db.seed import STEPS_GUIDANCE

        values = body.model_dump(exclude={"clear_api_key", "clear_image_api_key"})
        values["system_prompt"] += STEPS_GUIDANCE
        agent = db.save(Agent(id="agent_" + uuid4().hex[:12], is_custom=True, **values))
        await ws.broadcast_all({"type": "agents_updated"})
        return public_agent(agent)

    def validate_agent_tools(agent_id, body):
        if (
            body.name.casefold() in {"all", "所有人", "user"}
            or body.name.startswith("@")
            or any(a.id != agent_id and a.id.casefold() == body.name.casefold() for a in db.list(Agent))
        ):
            raise HTTPException(422, "此名称与已有 @ 标识冲突，请换一个名称")
        if any(
            t not in gateway.tools and not (t.startswith("mcp__") and t.endswith("*"))
            for t in body.allowed_tools
        ):
            raise HTTPException(422, "存在未知工具")
        if agent_id != "manager" and "dispatch_subtasks" in body.allowed_tools:
            raise HTTPException(422, "派单工具仅供总管家使用")
        if body.autonomy not in {"ask_first", "report_after", "autonomous"}:
            raise HTTPException(422, "无效的自主级别")

    @app.put("/api/agents/{agent_id}")
    async def configure_agent(agent_id: str, body: AgentInput):
        agent = db.get(Agent, agent_id)
        if not agent or agent.archived:
            raise HTTPException(404, "Agent 不存在")
        validate_agent_tools(agent_id, body)
        if any(
            a.id != agent_id and not a.archived and a.name.casefold() == body.name.casefold()
            for a in db.list(Agent)
        ):
            raise HTTPException(422, "Agent 名称已存在")
        for key, value in body.model_dump(
            exclude={"api_key", "clear_api_key", "image_api_key", "clear_image_api_key"}
        ).items():
            if key in {"avatar_key", "bubble_color", "reasoning_effort"} and key not in body.model_fields_set:
                continue
            setattr(agent, key, value)
        if body.clear_api_key:
            agent.api_key = None
        elif body.api_key:
            agent.api_key = body.api_key
        if body.clear_image_api_key:
            agent.image_api_key = None
        elif body.image_api_key:
            agent.image_api_key = body.image_api_key
        db.save(agent)
        await ws.broadcast_all({"type": "agents_updated"})
        return public_agent(agent)

    @app.delete("/api/agents/{agent_id}")
    async def delete_agent(agent_id: str):
        async with orchestrator.room_lifecycle_lock, AsyncExitStack() as stack:
            agent = db.get(Agent, agent_id)
            if not agent or agent.archived:
                raise HTTPException(404, "Agent 不存在")
            if not agent.is_custom:
                raise HTTPException(422, "内置成员不能删除，可在新会话中不选择该成员")
            for room in db.list(Room):
                await stack.enter_async_context(orchestrator.submit_locks.setdefault(room.id, asyncio.Lock()))
            agent.archived, agent.api_key, agent.image_api_key = True, None, None
            db.save(agent)
            for task in db.list(Task, Task.owner_agent == agent_id):
                if task.status not in {"done", "failed", "cancelled"}:
                    while task.parent_id:
                        task = db.get(Task, task.parent_id)
                    await orchestrator.cancel_request(task.id)
            for room in db.list(Room):
                if room.agent_ids:
                    room.agent_ids = [id_ for id_ in room.agent_ids if id_ != agent_id] or ["manager"]
                db.save(room)
                room.reply_targets = [
                    id_ for id_ in room.reply_targets if id_ != agent_id
                ] or orchestrator.default_targets(room.id)
                db.save(room)
            with Session(db.engine) as session:
                from sqlalchemy import delete

                session.exec(delete(ConversationGrant).where(ConversationGrant.agent_id == agent_id))
                session.commit()
        await ws.broadcast_all({"type": "agents_updated"})
        return {"ok": True}

    @app.get("/api/rooms")
    async def rooms():
        return db.list(Room)

    @app.post("/api/rooms", status_code=201)
    async def create_room(body: RoomInput):
        from app.repo_routes import validate_workspace

        workspace_path = validate_workspace(body.workspace_path, settings)
        if body.dm_agent_id or body.kind == "dm":
            dm_id = body.dm_agent_id or (body.agent_ids[0] if body.agent_ids else None)
            if not dm_id:
                raise HTTPException(422, "私聊需要指定 dm_agent_id")
            agent = db.get(Agent, dm_id)
            if not agent or agent.archived:
                raise HTTPException(404, "Agent 不存在")
            existing = next(
                (r for r in db.list(Room, Room.kind == "dm") if r.agent_ids == [agent.id]),
                None,
            )
            if existing:
                return JSONResponse(existing.model_dump(mode="json"), status_code=200)
            room = db.save(
                Room(
                    kind="dm",
                    name=body.name or agent.name,
                    workspace_path=workspace_path,
                    agent_ids=[agent.id],
                    reply_targets=[agent.id],
                    system_prompt=body.system_prompt,
                    web_search_enabled=body.web_search_enabled,
                )
            )
            await ws.broadcast_all({"type": "rooms_updated"})
            return room
        if not body.name:
            raise HTTPException(422, "项目名称不能为空")
        members = body.agent_ids or [a.id for a in db.list(Agent) if not a.archived]
        if any(not db.get(Agent, id_) or db.get(Agent, id_).archived for id_ in members):
            raise HTTPException(422, "会话包含不存在的 Agent")
        targets = body.reply_targets or (["manager"] if "manager" in members else [members[0]])
        if any(id_ not in members for id_ in targets):
            raise HTTPException(422, "默认接话对象必须是会话成员")
        room = db.save(
            Room(
                kind="group",
                name=body.name.strip(),
                workspace_path=workspace_path,
                agent_ids=list(dict.fromkeys(members)),
                reply_targets=list(dict.fromkeys(targets)),
                system_prompt=body.system_prompt,
                web_search_enabled=body.web_search_enabled,
            )
        )
        await ws.broadcast_all({"type": "rooms_updated"})
        return room

    @app.patch("/api/rooms/{room_id}")
    async def update_room(room_id: str, body: RoomUpdateInput):
        room = room_or_404(room_id)
        if body.workspace_path is not None:
            from app.repo_routes import validate_workspace

            value = validate_workspace(body.workspace_path, settings)
            if value != room.workspace_path and any(
                t.status not in {"done", "failed", "cancelled"}
                for t in db.list(Task, Task.room_id == room_id)
            ):
                raise HTTPException(409, "请先停止当前会话的未完成任务，再更改绑定目录")
            room.workspace_path = value
        if room.kind == "dm":
            if body.web_search_enabled is not None:
                room.web_search_enabled = body.web_search_enabled
            if body.system_prompt is not None:
                room.system_prompt = body.system_prompt
            if body.name is not None:
                room.name = body.name
        else:
            if body.name is not None:
                room.name = body.name
            if body.agent_ids is not None:
                if any(not db.get(Agent, id_) or db.get(Agent, id_).archived for id_ in body.agent_ids):
                    raise HTTPException(422, "会话包含不存在的 Agent")
                room.agent_ids = list(dict.fromkeys(body.agent_ids))
            if body.reply_targets is not None:
                members = room.agent_ids or [a.id for a in db.list(Agent) if not a.archived]
                if any(id_ not in members for id_ in body.reply_targets):
                    raise HTTPException(422, "默认接话对象必须是会话成员")
                room.reply_targets = list(dict.fromkeys(body.reply_targets))
            elif body.agent_ids is not None:
                room.reply_targets = [id_ for id_ in room.reply_targets if id_ in room.agent_ids] or [
                    room.agent_ids[0]
                ]
            if body.system_prompt is not None:
                room.system_prompt = body.system_prompt
            if body.web_search_enabled is not None:
                room.web_search_enabled = body.web_search_enabled
        if body.permission_mode is not None:
            room.permission_mode = body.permission_mode
        saved = db.save(room)
        await ws.broadcast(room_id, {"type": "room_updated", "room": saved.model_dump(mode="json")})
        await ws.broadcast_all({"type": "rooms_updated"})
        return saved

    @app.delete("/api/rooms/{room_id}")
    async def delete_room(room_id: str):
        try:
            return await orchestrator.delete_room(room_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/rooms/{room_id}/state")
    async def state(room_id: str):
        room = room_or_404(room_id)
        tasks = db.list(Task, Task.room_id == room_id)
        ids = {task.id for task in tasks}
        return {
            "kind": room.kind,
            "system_prompt": room.system_prompt,
            "messages": sorted(db.list(Message, Message.room_id == room_id), key=lambda m: m.id),
            "tasks": [orchestrator.public_task(t) for t in tasks],
            "approvals": [orchestrator.public_approval(a) for a in db.list(Approval) if a.task_id in ids],
            "clarifications": [
                orchestrator.public_clarification(q) for q in db.list(Clarification) if q.task_id in ids
            ],
            "reply_targets": room.reply_targets or ["manager"],
            "agent_ids": [a.id for a in orchestrator.room_agents(room_id)],
            "web_search_enabled": room.web_search_enabled,
            "permission_mode": room.permission_mode,
            "agent_names": {a.id: a.name for a in db.list(Agent) if a.archived},
        }

    @app.patch("/api/messages/{message_id}")
    async def edit_message(message_id: int, body: MessageEdit):
        try:
            message, task = await orchestrator.edit_message(message_id, body.content, body.revision)
            return {"message": message, "task_id": task.id}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/messages/{message_id}/recall")
    async def recall_message(message_id: int, body: MessageRecall):
        try:
            return await orchestrator.recall_message(message_id, body.revision)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/rooms/{room_id}/permissions")
    async def conversation_permissions(room_id: str):
        room_or_404(room_id)
        return db.list(ConversationGrant, ConversationGrant.room_id == room_id)

    @app.delete("/api/permissions/{grant_id}")
    async def revoke_permission(grant_id: str):
        with Session(db.engine) as session:
            grant = session.get(ConversationGrant, grant_id)
            if not grant:
                raise HTTPException(404, "会话授权不存在")
            room_id = grant.room_id
            session.delete(grant)
            session.commit()
        await orchestrator.emit(room_id, "permissions_updated")
        return {"ok": True}

    @app.post("/api/rooms/{room_id}/messages", status_code=202)
    async def send_message(room_id: str, body: ChatInput):
        room_or_404(room_id)
        try:
            task = await orchestrator.submit(
                room_id,
                body.content,
                body.attachment_ids,
                body.web_search,
                reply_to_task_id=body.reply_to_task_id,
            )
            return {"task_id": task.id}
        except RoomBusy as exc:
            raise HTTPException(429, str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/rooms/{room_id}/attachments", status_code=201)
    async def upload_attachment(room_id: str, file: UploadFile):
        from app.tools.documents import MAX_FILE_BYTES

        async with orchestrator.submit_locks.setdefault(room_id, asyncio.Lock()):
            room_or_404(room_id)
            chunks, size = [], 0
            try:
                while chunk := await file.read(65536):
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise HTTPException(413, "单个文件不能超过 20MB")
                    chunks.append(chunk)
            finally:
                await file.close()
            name = (file.filename or "attachment").replace("\\", "/").split("/")[-1][:200]
            suffix = Path(name).suffix[:15]
            item = Attachment(room_id=room_id, name=name, path="", size=size)
            item.path = f"uploads/{room_id}/{item.id}{suffix}"
            target = builtins.path(item.path)

            def write():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"".join(chunks))

            await builtins.file_io(target, write)
            db.save(item)
            attachment_data = {**item.model_dump(), "url": f"/api/rooms/{room_id}/attachments/{item.id}"}
            # Auto-wake tasks suspended waiting for file/upload readiness in this room.
            for prefix in ("upload", "file"):
                await orchestrator.wake_by_event_key(
                    prefix,
                    payload={"attachment": attachment_data},
                    room_id=room_id,
                    source="file_upload",
                    prefix=True,
                )
            return attachment_data

    @app.get("/api/rooms/{room_id}/attachments/{attachment_id}")
    async def download_attachment(room_id: str, attachment_id: str):
        room_or_404(room_id)
        item = db.get(Attachment, attachment_id)
        if not item or item.room_id != room_id:
            raise HTTPException(404, "附件不存在")
        path = builtins.path(item.path)
        if not path.is_file():
            raise HTTPException(404, "附件文件已移除")
        inline = path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        return FileResponse(
            path,
            filename=None if inline else item.name,
            media_type=None if inline else "application/octet-stream",
        )

    def public_search():
        return {
            "provider": settings.search_provider,
            "has_api_key": bool(settings.search_api_key),
            "searxng_url": settings.searxng_url,
        }

    @app.get("/api/search/config")
    async def get_search_config():
        return public_search()

    @app.put("/api/search/config")
    async def save_search_config(body: SearchInput):
        key = "" if body.clear_api_key else body.api_key or settings.search_api_key
        if body.provider in {"tavily", "serper"} and not key:
            raise HTTPException(422, "此搜索源需要 API Key")
        if body.provider == "searxng":
            try:
                AgentInput.valid_url(body.searxng_url)
                if not body.searxng_url:
                    raise ValueError()
            except ValueError as exc:
                raise HTTPException(422, "请填写 SearXNG 服务地址") from exc
        saved = db.get(AppSetting, "search") or AppSetting(id="search", value={})
        saved.value = {"provider": body.provider, "api_key": key, "searxng_url": body.searxng_url}
        db.save(saved)
        settings.search_provider, settings.search_api_key, settings.searxng_url = (
            body.provider,
            key,
            body.searxng_url,
        )
        return public_search()

    @app.post("/api/search/test")
    async def test_search():
        try:
            return await builtins.web_search({"query": "OpenAI"}, {})
        except Exception as exc:
            raise HTTPException(502, "搜索服务暂不可用，请核对搜索源配置或网络连接。") from exc

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str):
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        if task.status in {"done", "failed", "cancelled"}:
            return {"ok": True, "cancelled_ids": [], "status": task.status}
        ids = await orchestrator.cancel_request(task_id)
        await orchestrator.message(
            task.room_id,
            "已停止任务：" + task.title,
            sender_id=task.owner_agent,
            msg_type="milestone",
            task_id=task.id,
        )
        return {"ok": True, "cancelled_ids": sorted(ids), "status": "cancelled"}

    @app.post("/api/tasks/{task_id}/pause")
    async def pause_task(task_id: str, body: PauseInput | None = None):
        try:
            task = await orchestrator.pause_task(task_id, reason=(body.reason if body else "用户手动暂停"))
            return {"ok": True, "task": orchestrator.public_task(task)}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/tasks/{task_id}/resume", status_code=202)
    async def resume_task(task_id: str, body: ResumeInput | None = None):
        try:
            task = await orchestrator.resume_task(
                task_id,
                instruction=body.instruction if body else None,
                extra_steps=body.extra_steps if body else 12,
                force_replay_in_flight=body.force_replay_in_flight if body else False,
            )
            return {"ok": True, "task": orchestrator.public_task(task)}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/tasks/{task_id}/events", status_code=202)
    async def deliver_task_event(task_id: str, body: TaskEventInput | None = None):
        try:
            task = await orchestrator.wake_task(
                task_id,
                payload=body.payload if body else {},
                source=body.source if body else "webhook",
            )
            return {"ok": True, "task": orchestrator.public_task(task)}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/events/{event_key:path}", status_code=202)
    async def deliver_global_event(event_key: str, body: TaskEventInput | None = None):
        woken = await orchestrator.wake_by_event_key(
            event_key,
            payload=body.payload if body else {},
            room_id=body.room_id if body else None,
            source=body.source if body else "webhook",
        )
        return {"ok": True, "event_key": event_key, "woken_task_ids": woken}

    @app.get("/api/needs-you")
    async def needs_you():
        items = []
        for model, kind in [(Approval, "approval"), (Clarification, "clarification")]:
            for decision in db.list(model, model.status == "pending"):
                task = db.get(Task, decision.task_id)
                if not task or task.status in {"done", "failed", "cancelled"}:
                    continue
                room = db.get(Room, task.room_id)
                agent = db.get(Agent, decision.agent_id)
                items.append(
                    {
                        **decision.model_dump(exclude={"snapshot"}),
                        "kind": kind,
                        "room_id": task.room_id,
                        "room_name": room.name if room else "",
                        "task_title": task.title,
                        "agent_name": agent.name if agent else decision.agent_id,
                        "created_at": decision.created_at or task.created_at,
                    }
                )
        return sorted(items, key=lambda item: str(item["created_at"]), reverse=True)

    @app.get("/api/tasks/{task_id}")
    async def task_detail(task_id: str):
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        return task.model_dump(exclude={"snapshot"})

    @app.post("/api/clarifications/{clarification_id}/answer", status_code=202)
    async def answer_clarification(clarification_id: str, body: ClarificationAnswer):
        try:
            return orchestrator.public_clarification(
                await orchestrator.answer_clarification(clarification_id, body.answer)
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/api/approvals/{approval_id}/decide", status_code=202)
    async def decide(approval_id: str, body: Decision):
        try:
            return orchestrator.public_approval(
                await orchestrator.decide(approval_id, body.approved, body.scope)
            )
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RoomBusy as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.get("/api/rooms/{room_id}/memories")
    async def memories(room_id: str):
        room_or_404(room_id)
        return db.list(Memory, Memory.room_id == room_id)

    @app.delete("/api/memories/{memory_id}")
    async def forget(memory_id: str):
        with Session(db.engine) as session:
            item = session.get(Memory, memory_id)
            if not item:
                raise HTTPException(404, "记忆不存在")
            session.delete(item)
            session.commit()
        return {"ok": True}

    @app.get("/api/files/{path:path}")
    async def artifact(path: str):
        try:
            target = builtins.path(path)
        except PermissionError as exc:
            raise HTTPException(403, str(exc)) from exc
        if not target.is_file():
            raise HTTPException(404, "文件不存在")
        inline = target.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        return FileResponse(
            target,
            filename=None if inline else target.name,
            media_type=None if inline else "application/octet-stream",
        )

    @app.websocket("/ws/{room_id}")
    async def websocket(socket: WebSocket, room_id: str):
        remote_ok = (
            settings.access_token
            or not socket.client
            or socket.client.host in {"127.0.0.1", "::1", "testclient"}
        )
        if (
            not authorized(socket.headers, socket.cookies)
            or not trusted_origin(socket.headers.get("origin"), socket.headers.get("host"))
            or not remote_ok
        ):
            await socket.close(code=1008)
            return
        if not db.get(Room, room_id):
            await socket.close(code=1008)
            return
        queue = await ws.connect(room_id, socket)

        async def send():
            while True:
                await socket.send_json(await queue.get())

        sender = asyncio.create_task(send())
        try:
            while True:
                await socket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            ws.disconnect(room_id, socket)
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    from app.mcp_routes import register_mcp_routes
    from app.repo_routes import register_repo_routes
    from app.trace_routes import register_trace_routes
    from app.trigger_routes import register_trigger_routes

    register_mcp_routes(app, mcp_manager)
    register_repo_routes(app, db, settings, builtins, ws)
    register_trigger_routes(app, db, settings, orchestrator, scheduler)
    register_trace_routes(app, orchestrator.tracer)
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app


app = create_app()
