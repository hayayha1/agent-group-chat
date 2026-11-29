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
from pydantic import BaseModel, Field, field_validator
from sqlmodel import Session

from app.config import Settings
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
from app.tools.orchestrator_tools import register_dispatch
from app.ws.manager import ConnectionManager


class ChatInput(BaseModel):
    content: str = Field(min_length=1, max_length=30000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=10)
    web_search: bool = False

    @field_validator("content")
    @classmethod
    def meaningful(cls, value):
        if not value.strip():
            raise ValueError("消息不能为空")
        return value.strip()


class Decision(BaseModel):
    approved: bool
    scope: Literal["once", "conversation"] = "once"


class MessageEdit(ChatInput):
    revision: int | None = Field(default=None, ge=0)


class MessageRecall(BaseModel):
    revision: int | None = Field(default=None, ge=0)


class RoomInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    agent_ids: list[str] | None = Field(default=None, min_length=1, max_length=50)
    reply_targets: list[str] | None = Field(default=None, min_length=1, max_length=50)
    system_prompt: str = Field(default="", max_length=10000)
    web_search_enabled: bool = True

    @field_validator("name")
    @classmethod
    def room_name(cls, value):
        if not value.strip():
            raise ValueError("项目名称不能为空")
        return value.strip()


class AgentInput(BaseModel):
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


def create_app(settings=None, llm=None):
    settings = settings or Settings()
    db = Database(settings.database_url)
    ws = ConnectionManager()
    client = llm or OpenAICompatibleClient(settings)
    gateway = ToolGateway()
    builtins = Builtins(settings, client, db)
    builtins.register(gateway)
    orchestrator = Orchestrator(db, settings, client, gateway, ws)
    register_dispatch(gateway, orchestrator)

    @asynccontextmanager
    async def lifespan(app):
        db.init()
        seed(db)
        saved_search = db.get(AppSetting, "search")
        if saved_search:
            settings.search_provider = saved_search.value["provider"]
            settings.search_api_key = saved_search.value.get("api_key", "")
            settings.searxng_url = saved_search.value.get("searxng_url", "")
        await orchestrator.recover()
        yield
        await orchestrator.shutdown()
        db.engine.dispose()

    app = FastAPI(title="Multi-Agent 工作台", lifespan=lifespan)
    app.state.orchestrator = orchestrator
    app.state.db = db
    app.state.settings = settings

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
            if request.url.path not in {"/api/health", "/api/session"} and not authorized(
                request.headers, request.cookies
            ):
                return JSONResponse({"detail": "请输入访问口令"}, status_code=401)
            if (
                not settings.access_token
                and request.client
                and request.client.host not in {"127.0.0.1", "::1", "testclient"}
            ):
                return JSONResponse({"detail": "远程访问前请设置 ACCESS_TOKEN"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
            "img-src 'self' https: data:; connect-src 'self'; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    def room_or_404(room_id):
        if not db.get(Room, room_id):
            raise HTTPException(404, "房间不存在")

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
        if any(t not in gateway.tools for t in body.allowed_tools):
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
        members = body.agent_ids or [a.id for a in db.list(Agent) if not a.archived]
        if any(not db.get(Agent, id_) or db.get(Agent, id_).archived for id_ in members):
            raise HTTPException(422, "会话包含不存在的 Agent")
        targets = body.reply_targets or (["manager"] if "manager" in members else [members[0]])
        if any(id_ not in members for id_ in targets):
            raise HTTPException(422, "默认接话对象必须是会话成员")
        return db.save(
            Room(
                name=body.name.strip(),
                agent_ids=list(dict.fromkeys(members)),
                reply_targets=list(dict.fromkeys(targets)),
                system_prompt=body.system_prompt,
                web_search_enabled=body.web_search_enabled,
            )
        )

    @app.delete("/api/rooms/{room_id}")
    async def delete_room(room_id: str):
        try:
            return await orchestrator.delete_room(room_id)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/rooms/{room_id}/state")
    async def state(room_id: str):
        room_or_404(room_id)
        tasks = db.list(Task, Task.room_id == room_id)
        ids = {task.id for task in tasks}
        return {
            "messages": sorted(db.list(Message, Message.room_id == room_id), key=lambda m: m.id),
            "tasks": [orchestrator.public_task(t) for t in tasks],
            "approvals": [orchestrator.public_approval(a) for a in db.list(Approval) if a.task_id in ids],
            "reply_targets": db.get(Room, room_id).reply_targets or ["manager"],
            "agent_ids": [a.id for a in orchestrator.room_agents(room_id)],
            "web_search_enabled": db.get(Room, room_id).web_search_enabled,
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
            task = await orchestrator.submit(room_id, body.content, body.attachment_ids, body.web_search)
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
            return {**item.model_dump(), "url": f"/api/rooms/{room_id}/attachments/{item.id}"}

    @app.get("/api/rooms/{room_id}/attachments/{attachment_id}")
    async def download_attachment(room_id: str, attachment_id: str):
        room_or_404(room_id)
        item = db.get(Attachment, attachment_id)
        if not item or item.room_id != room_id:
            raise HTTPException(404, "附件不存在")
        path = builtins.path(item.path)
        if not path.is_file():
            raise HTTPException(404, "附件文件已移除")
        return FileResponse(path, filename=item.name, media_type="application/octet-stream")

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
        db.save(
            AppSetting(
                id="search",
                value={"provider": body.provider, "api_key": key, "searxng_url": body.searxng_url},
            )
        )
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

    @app.get("/api/tasks/{task_id}")
    async def task_detail(task_id: str):
        task = db.get(Task, task_id)
        if not task:
            raise HTTPException(404, "任务不存在")
        return task.model_dump(exclude={"snapshot"})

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

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app


app = create_app()
