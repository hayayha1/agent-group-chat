from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import JSON, Column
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
    allowed_tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    autonomy: str = "report_after"


class Room(SQLModel, table=True):
    __tablename__ = "rooms"
    id: str = Field(default_factory=uid, primary_key=True)
    name: str = "新项目"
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


class Task(SQLModel, table=True):
    __tablename__ = "tasks"
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    parent_id: str | None = Field(default=None, index=True)
    title: str
    description: str
    owner_agent: str = Field(foreign_key="agents.id")
    status: str = "todo"
    progress_logs: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    result: str | None = None
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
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
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON))
    decided_at: datetime | None = None


class Memory(SQLModel, table=True):
    __tablename__ = "memories"
    id: str = Field(default_factory=uid, primary_key=True)
    room_id: str = Field(foreign_key="rooms.id", index=True)
    agent_id: str = Field(foreign_key="agents.id")
    content: str
    created_at: datetime = Field(default_factory=now)
