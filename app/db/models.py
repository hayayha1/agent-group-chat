from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import JSON, Column, UniqueConstraint
from sqlmodel import Field, SQLModel


def now():
    return datetime.now(timezone.utc)


def uid():
    return uuid4().hex


class Agent(SQLModel, table=True):
    __tablename__ = "agents"
    id: str = Field(primary_key=True)
    name: str
    role: str
    system_prompt: str
    base_url: str | None = None
    api_key: str | None = None
    model: str | None = None
    image_model: str | None = None
    image_base_url: str | None = None
    image_api_key: str | None = None
    allowed_tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    autonomy: str = "report_after"
    permission_mode: str | None = None
    avatar_key: str | None = None
    bubble_color: str | None = None
    reasoning_effort: str | None = None
    harness: str = "builtin"
    is_custom: bool = False
    archived: bool = False


class Room(SQLModel, table=True):
    __tablename__ = "rooms"
    id: str = Field(default_factory=uid, primary_key=True)
    kind: str = "group"
    name: str = "新项目"
    workspace_path: str = ""
    compacted_summary: str = ""
    compacted_until_msg_id: int = 0
    reply_targets: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    agent_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    system_prompt: str = ""
    web_search_enabled: bool = True
    permission_mode: str | None = None
    created_at: datetime = Field(default_factory=now)


class ConversationGrant(SQLModel, table=True):
    __tablename__ = "conversation_grants"
    __table_args__ = (UniqueConstraint("room_id", "agent_id", "tool_name"),)
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    agent_id: str = Field(foreign_key="agents.id")
    tool_name: str
    created_at: datetime = Field(default_factory=now)


class Message(SQLModel, table=True):
    __tablename__ = "messages"
    id: int | None = Field(default=None, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    sender_type: str = "agent"
    sender_id: str = "manager"
    msg_type: str = "chat"
    content: str
    mentions: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    task_id: str | None = None
    created_at: datetime = Field(default_factory=now)
    status: str = "active"
    revision: int = 0
    edited_at: datetime | None = None
    attachments: list[dict] = Field(default_factory=list, sa_column=Column(JSON))


class Attachment(SQLModel, table=True):
    __tablename__ = "attachments"
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    name: str
    path: str
    size: int
    created_at: datetime = Field(default_factory=now)


class AppSetting(SQLModel, table=True):
    __tablename__ = "app_settings"
    id: str = Field(primary_key=True)
    value: dict = Field(default_factory=dict, sa_column=Column(JSON))


class Task(SQLModel, table=True):
    __tablename__ = "tasks"
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    parent_id: str | None = Field(default=None, index=True)
    title: str
    description: str
    owner_agent: str = Field(foreign_key="agents.id")
    status: str = "todo"
    show_on_board: bool = True
    intent: str = "work"
    execution_mode: str = "workflow"
    reply_in_chat: bool = False
    steps: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    progress_logs: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    result: str | None = None
    trigger_id: str | None = None
    quiet_if_ok: bool = False
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    acceptance_criteria: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    tool_receipts: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    pause_reason: str = ""
    wait_event: dict = Field(default_factory=dict, sa_column=Column(JSON))
    resume_count: int = 0
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)


class Approval(SQLModel, table=True):
    __tablename__ = "approvals"
    id: str = Field(default_factory=uid, primary_key=True)
    task_id: str = Field(foreign_key="tasks.id", index=True)
    agent_id: str = Field(foreign_key="agents.id")
    tool_name: str
    tool_args: dict = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "pending"
    scope: str = "once"
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    decided_at: datetime | None = None
    created_at: datetime = Field(default_factory=now)


class Clarification(SQLModel, table=True):
    __tablename__ = "clarifications"
    id: str = Field(default_factory=uid, primary_key=True)
    task_id: str = Field(foreign_key="tasks.id", index=True)
    agent_id: str = Field(foreign_key="agents.id")
    question: str
    options: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    allow_custom: bool = True
    context: str = ""
    status: str = "pending"
    answer: str | None = None
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=now)


class Trigger(SQLModel, table=True):
    __tablename__ = "triggers"
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    name: str
    kind: str
    enabled: bool = True
    interval_seconds: int | None = None
    cron_expr: str | None = None
    webhook_secret: str | None = None
    target_agent_id: str = "manager"
    prompt_template: str
    quiet_if_ok: bool = True
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    last_status: str = "idle"
    last_summary: str = ""
    last_task_id: str | None = None
    created_at: datetime = Field(default_factory=now)


class TriggerRun(SQLModel, table=True):
    __tablename__ = "trigger_runs"
    id: str = Field(default_factory=uid, primary_key=True)
    trigger_id: str = Field(foreign_key="triggers.id", index=True)
    task_id: str | None = None
    status: str = "running"
    summary: str = ""
    created_at: datetime = Field(default_factory=now)


class Memory(SQLModel, table=True):
    __tablename__ = "memories"
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    agent_id: str = Field(foreign_key="agents.id")
    content: str
    created_at: datetime = Field(default_factory=now)


class AuditSpan(SQLModel, table=True):
    __tablename__ = "audit_spans"
    id: str = Field(default_factory=uid, primary_key=True)
    trace_id: str = Field(index=True)
    room_id: str = Field(index=True)
    task_id: str = Field(index=True)
    parent_task_id: str | None = Field(default=None, index=True)
    agent_id: str = Field(index=True)
    kind: str = Field(index=True)  # llm | tool | compaction | approval | clarification | steering | task | error
    name: str = ""
    status: str = "ok"
    step: int = 0
    started_at: datetime = Field(default_factory=now, index=True)
    ended_at: datetime = Field(default_factory=now)
    duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    summary: str = ""
    detail: dict = Field(default_factory=dict, sa_column=Column(JSON))
