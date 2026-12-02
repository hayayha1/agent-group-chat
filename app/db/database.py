from pathlib import Path

from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select


class Database:
    def __init__(self, url: str):
        if url.startswith("sqlite:///") and ":memory:" not in url:
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(url, connect_args={"check_same_thread": False})

        @event.listens_for(self.engine, "connect")
        def configure(connection, _):
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")

    def init(self):
        SQLModel.metadata.create_all(self.engine)
        additions = {
            "agents": {
                "image_model": "VARCHAR",
                "image_base_url": "VARCHAR",
                "image_api_key": "VARCHAR",
                "permission_mode": "VARCHAR",
                "avatar_key": "VARCHAR",
                "bubble_color": "VARCHAR",
                "reasoning_effort": "VARCHAR",
                "harness": "VARCHAR NOT NULL DEFAULT 'builtin'",
                "is_custom": "BOOLEAN NOT NULL DEFAULT 0",
                "archived": "BOOLEAN NOT NULL DEFAULT 0",
            },
            "rooms": {
                "workspace_path": "VARCHAR NOT NULL DEFAULT ''",
                "kind": "VARCHAR NOT NULL DEFAULT 'group'",
                "compacted_summary": "TEXT NOT NULL DEFAULT ''",
                "compacted_until_msg_id": "INTEGER NOT NULL DEFAULT 0",
                "reply_targets": "JSON NOT NULL DEFAULT '[]'",
                "agent_ids": "JSON NOT NULL DEFAULT '[]'",
                "system_prompt": "TEXT NOT NULL DEFAULT ''",
                "web_search_enabled": "BOOLEAN NOT NULL DEFAULT 1",
                "permission_mode": "VARCHAR",
            },
            "messages": {
                "status": "VARCHAR NOT NULL DEFAULT 'active'",
                "revision": "INTEGER NOT NULL DEFAULT 0",
                "edited_at": "DATETIME",
                "attachments": "JSON NOT NULL DEFAULT '[]'",
            },
            "approvals": {"scope": "VARCHAR NOT NULL DEFAULT 'once'", "created_at": "DATETIME"},
            "clarifications": {"created_at": "DATETIME"},
            "tasks": {
                "trigger_id": "VARCHAR",
                "quiet_if_ok": "BOOLEAN NOT NULL DEFAULT 0",
                "acceptance_criteria": "JSON NOT NULL DEFAULT '[]'",
                "tool_receipts": "JSON NOT NULL DEFAULT '[]'",
                "show_on_board": "BOOLEAN NOT NULL DEFAULT 1",
                "steps": "JSON NOT NULL DEFAULT '[]'",
                "intent": "VARCHAR NOT NULL DEFAULT 'work'",
                "execution_mode": "VARCHAR NOT NULL DEFAULT 'workflow'",
                "reply_in_chat": "BOOLEAN NOT NULL DEFAULT 0",
                "pause_reason": "TEXT NOT NULL DEFAULT ''",
                "wait_event": "JSON NOT NULL DEFAULT '{}'",
                "resume_count": "INTEGER NOT NULL DEFAULT 0",
            },
            "triggers": {},
            "trigger_runs": {},
            "audit_spans": {},
        }
        with self.engine.begin() as connection:
            for table, fields in additions.items():
                columns = {row[1] for row in connection.exec_driver_sql(f"PRAGMA table_info({table})")}
                for name, definition in fields.items():
                    if name not in columns:
                        connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def save(self, obj):
        with Session(self.engine, expire_on_commit=False) as session:
            session.add(obj)
            session.commit()
            session.refresh(obj)
        return obj

    def get(self, model, key):
        with Session(self.engine) as session:
            return session.get(model, key)

    def list(self, model, *conditions):
        with Session(self.engine) as session:
            return list(session.exec(select(model).where(*conditions)))
