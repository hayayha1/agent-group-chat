import hmac
import json
import secrets

from croniter import croniter
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete
from sqlmodel import Session
from typing import Literal

from app.db.models import Trigger, TriggerRun, Room
from app.runtime.triggers import next_due
from app.runtime.skills import discover_skills


class TriggerInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["cron", "webhook"]
    enabled: bool = True
    interval_seconds: int | None = Field(default=None, ge=15, le=31536000)
    cron_expr: str | None = Field(default=None, max_length=100)
    target_agent_id: str = "manager"
    prompt_template: str = Field(min_length=1, max_length=16000)
    quiet_if_ok: bool = True

    @model_validator(mode="after")
    def schedule_valid(self):
        if self.kind == "cron":
            if bool(self.interval_seconds) == bool(self.cron_expr):
                raise ValueError("定时触发器请选择固定间隔或 Cron 表达式之一")
            if self.cron_expr and (len(self.cron_expr.split()) != 5 or not croniter.is_valid(self.cron_expr)):
                raise ValueError("请输入合法的五段 Cron 表达式")
        return self


class TriggerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    enabled: bool | None = None
    interval_seconds: int | None = Field(default=None, ge=15, le=31536000)
    cron_expr: str | None = Field(default=None, max_length=100)
    target_agent_id: str | None = None
    prompt_template: str | None = Field(default=None, min_length=1, max_length=16000)
    quiet_if_ok: bool | None = None


def public_trigger(trigger):
    return {
        **trigger.model_dump(exclude={"webhook_secret"}),
        "has_webhook_secret": bool(trigger.webhook_secret),
    }


def register_trigger_routes(app, db, settings, orchestrator, scheduler):
    def room(id_):
        value = db.get(Room, id_)
        if not value:
            raise HTTPException(404, "会话不存在")
        return value

    def item(room_id, id_):
        room(room_id)
        value = db.get(Trigger, id_)
        if not value or value.room_id != room_id:
            raise HTTPException(404, "触发器不存在")
        return value

    def validate_target(room_id, target):
        if target not in {a.id for a in orchestrator.room_agents(room_id)}:
            raise HTTPException(422, "目标 Agent 不在当前会话")

    @app.get("/api/skills")
    async def skills(room_id: str | None = None):
        return discover_skills(
            (room(room_id).workspace_path or settings.workspace_dir) if room_id else settings.workspace_dir
        )

    @app.get("/api/rooms/{room_id}/triggers")
    async def triggers(room_id: str):
        room(room_id)
        return [
            {
                **public_trigger(t),
                "runs": [
                    row.model_dump()
                    for row in sorted(
                        db.list(TriggerRun, TriggerRun.trigger_id == t.id),
                        key=lambda row: row.created_at,
                        reverse=True,
                    )[:20]
                ],
            }
            for t in db.list(Trigger, Trigger.room_id == room_id)
        ]

    @app.post("/api/rooms/{room_id}/triggers", status_code=201)
    async def create(room_id: str, body: TriggerInput):
        room(room_id)
        validate_target(room_id, body.target_agent_id)
        if len(db.list(Trigger, Trigger.room_id == room_id)) >= 50:
            raise HTTPException(422, "每个会话最多 50 个触发器")
        trigger = Trigger(
            room_id=room_id,
            webhook_secret=secrets.token_urlsafe(32) if body.kind == "webhook" else None,
            **body.model_dump(),
        )
        trigger.next_run_at = next_due(trigger, settings)
        db.save(trigger)
        return {**public_trigger(trigger), "webhook_secret": trigger.webhook_secret}

    @app.patch("/api/rooms/{room_id}/triggers/{id_}")
    async def update(room_id: str, id_: str, body: TriggerUpdate):
        trigger = item(room_id, id_)
        values = {**trigger.model_dump(), **body.model_dump(exclude_unset=True)}
        try:
            parsed = TriggerInput.model_validate(values)
        except ValueError as exc:
            raise HTTPException(422, "无效触发器配置或定时间隔") from exc
        validate_target(room_id, parsed.target_agent_id)
        for key, value in parsed.model_dump().items():
            setattr(trigger, key, value)
        trigger.next_run_at = next_due(trigger, settings)
        db.save(trigger)
        return public_trigger(trigger)

    @app.delete("/api/rooms/{room_id}/triggers/{id_}")
    async def remove(room_id: str, id_: str):
        trigger = item(room_id, id_)
        if id_ in scheduler.jobs:
            raise HTTPException(409, "请先通过 @Agent 停止当前触发任务后再删除")
        with Session(db.engine) as session:
            session.exec(delete(TriggerRun).where(TriggerRun.trigger_id == id_))
            session.delete(trigger)
            session.commit()
        return {"ok": True}

    @app.post("/api/triggers/{id_}/run", status_code=202)
    async def run(id_: str):
        try:
            return {"task_id": (await scheduler.fire(id_)).id}
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/hooks/{id_}", status_code=202)
    async def hook(id_: str, request: Request):
        trigger = db.get(Trigger, id_)
        supplied = request.headers.get("X-Trigger-Secret", "")
        if (
            not trigger
            or trigger.kind != "webhook"
            or not trigger.webhook_secret
            or not hmac.compare_digest(supplied.encode("utf-8"), trigger.webhook_secret.encode("utf-8"))
        ):
            raise HTTPException(403, "Webhook 密钥无效")
        if not trigger.enabled:
            raise HTTPException(409, "触发器已停用")
        chunks = bytearray()
        async for chunk in request.stream():
            if len(chunks) + len(chunk) > 64000:
                raise HTTPException(413, "Webhook 数据超过 64KB")
            chunks.extend(chunk)
        try:
            payload = json.loads(chunks) if chunks else {}
        except ValueError as exc:
            raise HTTPException(422, "Webhook 必须为 JSON") from exc
        try:
            return {"task_id": (await scheduler.fire(id_, payload)).id}
        except (ValueError, LookupError) as exc:
            raise HTTPException(409, str(exc)) from exc
