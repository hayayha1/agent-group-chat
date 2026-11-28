import asyncio
import copy

import pytest

from app.db.models import Message, Task
from app.llm.types import LLMResponse, StreamChunk, ToolCall
from app.runtime.intent import IntentRouter
from app.tools.gateway import ToolGateway
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import make_orchestrator, until


@pytest.mark.parametrize(
    "text",
    [
        "你好",
        "谢谢！",
        "解释下rag",
        "请简单解释一下 RAG",
        "介绍下你的能力",
        "什么是向量数据库？",
        "比较 RAG 和微调",
        "解释如何运行 Python 脚本",
        "怎么运行 nvidia-smi？",
        "讲讲如何生成图片",
        "解释计算采暖季电费的方法",
        "解释模型如何输出文档",
        "Explain RAG",
        "What is retrieval augmented generation?",
        "How to run a Python script?",
        "RAG 是什么",
        "写一首春天的诗",
        "2+2 等于几",
        "写一个求和函数",
    ],
)
def test_direct_answers_are_chat_regardless_of_role(text):
    assert IntentRouter().classify(text).mode == "chat"


@pytest.mark.parametrize(
    "text",
    [
        "检索今天的 AI 新闻",
        "查今天科技新闻",
        "生成一张海报",
        "画一只猫",
        "运行 nvidia-smi",
        "检查 GPU 使用率",
        "读取 workspace/report.txt",
        "保存结果到文件",
        "调研 RAG 最新论文并整理报告",
        "解释 RAG，并检索原始论文",
        "解释 RAG，附真实来源",
        "解释今天最新的 RAG 研究",
        "Run a Python script",
        "Search today's AI news",
        "你好，请检查服务器环境",
        "记住我的名字叫小明",
        "收集哈尔滨采暖资料，计算费用，输出一份简短对比方案推荐文档",
        "1. 收集两种采暖方案的基础参数；2. 计算150天的预估电费；3. 输出推荐文档",
    ],
)
def test_explicit_actions_still_enable_work(text):
    assert IntentRouter().classify(text).mode == "work"


@pytest.mark.parametrize("prefix", ["", "@manager ", "@artist ", "@researcher ", "@ops "])
@pytest.mark.parametrize("question", ["你好", "解释下rag"])
async def test_chat_never_offers_tools_or_enters_board(db, settings, prefix, question):
    class Answer:
        def __init__(self):
            self.tools = []

        async def stream(self, agent, messages, tools):
            self.tools.append(copy.deepcopy(tools))
            yield StreamChunk(response=LLMResponse("直接回答：" + question))

    client = Answer()
    orch, ws = make_orchestrator(db, settings, client, ToolGateway())
    try:
        task = await orch.submit("default", prefix + question)
        await until(lambda: db.get(Task, task.id).status == "done")
        assert client.tools == [[]]
        assert not db.get(Task, task.id).show_on_board
        assert not db.get(Task, task.id).steps
        assert all(
            not event["task"]["show_on_board"] for _, event in ws.events if event["type"] == "task_updated"
        )
        assert len(db.list(Message, Message.msg_type == "summary")) == 1
    finally:
        await orch.shutdown()


async def test_overplanning_model_cannot_promote_conversation(db, settings):
    client = MockLLM(
        [
            LLMResponse(tool_calls=[ToolCall("p", "plan_steps", '{"steps":["搜索论文","整理说明"]}')]),
            LLMResponse("RAG 是检索增强生成。"),
        ]
    )
    orch, _ = make_orchestrator(db, settings, client, ToolGateway())
    try:
        task = await orch.submit("default", "@researcher 解释下rag")
        await until(lambda: db.get(Task, task.id).status == "done")
        assert not db.get(Task, task.id).show_on_board and not db.get(Task, task.id).steps
        with pytest.raises(PermissionError):
            await orch.plan_steps({"steps": ["多余规划"]}, {"task_id": task.id})
        with pytest.raises(PermissionError):
            await orch.dispatch({"subtasks": []}, {"task_id": task.id})
    finally:
        await orch.shutdown()


async def test_broadcast_survives_restart_without_duplicate_or_hidden_replies(db, settings):
    release = asyncio.Event()

    class Team:
        async def stream(self, agent, messages, tools):
            await release.wait()
            yield StreamChunk(delta=agent.name + "：你好")
            yield StreamChunk(response=LLMResponse(agent.name + "：你好"))

    first, _ = make_orchestrator(db, settings, Team(), ToolGateway())
    task = await first.submit("default", "@所有人 你好")
    await until(lambda: len(db.list(Task, Task.parent_id == task.id)) == 4)
    await first.shutdown()
    second, events = make_orchestrator(db, settings, Team(), ToolGateway())
    try:
        await second.recover()
        release.set()
        await until(lambda: db.get(Task, task.id).status == "done")
        assert len(db.list(Task)) == 5
        replies = db.list(Message, Message.msg_type == "summary")
        assert len(replies) == 4
        assert {m.sender_id for m in replies} == {"manager", "artist", "researcher", "ops"}
        assert all(
            event["task_id"] != task.id for _, event in events.events if event["type"] == "agent_stream_delta"
        )
        assert not any(t.show_on_board for t in db.list(Task))
    finally:
        await second.shutdown()


async def test_old_chat_cards_hidden_and_read_only_misroute_resumed(db, settings):
    old = db.save(
        Task(
            room_id="default",
            owner_agent="researcher",
            title="解释RAG",
            description="解释下rag",
            steps=[{"id": "s1", "title": "检索论文", "status": "in_progress"}],
            status="in_progress",
        )
    )
    finished = db.save(
        Task(
            room_id="default",
            owner_agent="ops",
            title="你好",
            description="你好",
            status="done",
            result="你好",
        )
    )
    orch, _ = make_orchestrator(db, settings, MockLLM([LLMResponse("直接解释RAG")]), ToolGateway())
    try:
        await orch.recover()
        await until(lambda: db.get(Task, old.id).status == "done")
        assert not db.get(Task, old.id).show_on_board
        assert db.get(Task, old.id).result == "直接解释RAG"
        assert not db.get(Task, finished.id).show_on_board
        assert db.get(Task, finished.id).result == "你好"
    finally:
        await orch.shutdown()
