import copy
from collections import deque

import pytest

from app.config import Settings
from app.db.database import Database
from app.db.models import Agent
from app.db.seed import seed
from app.llm.types import LLMResponse, StreamChunk
from app.tools.gateway import Tool, ToolGateway


class MockLLM:
    def __init__(self, responses=()):
        self.responses = deque(responses)
        self.inputs = []

    async def stream(self, agent, messages, tools):
        self.inputs.append((agent.id, copy.deepcopy(messages)))
        response = self.responses.popleft() if self.responses else LLMResponse("完成")
        if response.content:
            yield StreamChunk(delta=response.content)
        yield StreamChunk(response=response)


@pytest.fixture
def settings(tmp_path):
    (tmp_path / "workspace").mkdir()
    return Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'test.db'}", workspace_dir=tmp_path / "workspace"
    )


@pytest.fixture
def db(settings):
    database = Database(settings.database_url)
    database.init()
    seed(database)
    yield database
    database.engine.dispose()


@pytest.fixture
def agent():
    return Agent(
        id="ops", name="执行官", role="test", system_prompt="独立执行", allowed_tools=["echo", "danger"]
    )


@pytest.fixture
def gateway():
    result = ToolGateway()
    result.register(Tool("echo", "echo", {}, lambda args, ctx: args))
    result.register(Tool("danger", "danger", {}, lambda args, ctx: "executed", "ask"))
    return result
