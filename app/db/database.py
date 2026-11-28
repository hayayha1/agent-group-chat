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
        with self.engine.begin() as connection:
            columns = {row[1] for row in connection.exec_driver_sql("PRAGMA table_info(agents)")}
            if "image_model" not in columns:
                connection.exec_driver_sql("ALTER TABLE agents ADD COLUMN image_model VARCHAR")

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
