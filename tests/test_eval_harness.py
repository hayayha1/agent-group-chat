from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.eval_cli import MockEvalClient, run_eval_task
from app.llm.client import OpenAICompatibleClient
from app.llm.types import TokenUsage
from evals.harbor_adapter import MyMultiAgentHarborAdapter


class _AsyncStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def __aiter__(self):
        async def _gen():
            for chunk in self._chunks:
                yield chunk

        return _gen()


@pytest.mark.asyncio
async def test_client_extracts_cached_tokens(monkeypatch):
    chunks = [
        SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(delta=SimpleNamespace(content="ok", tool_calls=[]))],
        ),
        SimpleNamespace(
            usage=SimpleNamespace(
                prompt_tokens=200,
                completion_tokens=15,
                prompt_tokens_details=SimpleNamespace(cached_tokens=150),
            ),
            choices=[],
        ),
    ]

    async def fake_create(**kwargs):
        return _AsyncStream(chunks)

    fake_openai = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create))
    )
    settings = Settings(_env_file=None, openai_api_key="test-key")
    client = OpenAICompatibleClient(settings)
    monkeypatch.setattr(client, "_get_client", lambda agent: fake_openai)

    agent = SimpleNamespace(
        model="deepseek-v4.1-flash",
        temperature=0.2,
        api_key="",
        base_url="",
        reasoning_effort="",
    )
    final = None
    async for chunk in client.stream(agent, [{"role": "user", "content": "hi"}], []):
        if chunk.response:
            final = chunk.response

    assert final is not None
    assert final.usage == TokenUsage(prompt_tokens=200, completion_tokens=15, cached_tokens=150)


@pytest.mark.asyncio
async def test_eval_cli_headless_run_reports_cached_tokens(tmp_path):
    report = await run_eval_task(
        "Say hello and finish.",
        tmp_path,
        client_override=MockEvalClient(),
    )
    assert report["status"] == "done"
    assert report["usage"]["prompt_tokens"] == 160
    assert report["usage"]["completion_tokens"] == 18
    assert report["usage"]["cached_tokens"] == 120
    assert report["usage"]["cache_hit_rate"] == 0.75
    assert report["trace"]["llm_calls"] == 1


@pytest.mark.asyncio
async def test_harbor_adapter_runs_and_populates_context():
    report_payload = {
        "status": "done",
        "duration_ms": 420,
        "usage": {
            "prompt_tokens": 500,
            "completion_tokens": 80,
            "cached_tokens": 350,
            "cache_hit_rate": 0.7,
        },
    }

    class FakeEnv:
        def __init__(self):
            self.commands = []

        async def exec(self, command: str):
            self.commands.append(command)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        async def read_file(self, path: str) -> str:
            assert path == "/tmp/eval_report.json"
            return json.dumps(report_payload)

    adapter = MyMultiAgentHarborAdapter(model_name="deepseek-v4.1-flash")
    env = FakeEnv()
    ctx = SimpleNamespace(n_input_tokens=0, n_output_tokens=0, n_cache_tokens=0, metadata={})

    result = await adapter.run("Fix bug", env, ctx)

    assert adapter.name() == "my-multi-agent"
    assert len(env.commands) == 1
    assert "app.eval_cli" in env.commands[0]
    assert "--model deepseek-v4.1-flash" in env.commands[0]
    assert result["status"] == "done"
    assert ctx.n_input_tokens == 500
    assert ctx.n_output_tokens == 80
    assert ctx.n_cache_tokens == 350
    assert ctx.metadata["my_multi_agent"]["duration_ms"] == 420


def test_loop_guard_consecutive_error_warning():
    from app.runtime.loops import LoopGuard

    state = {
        "messages": [
            {
                "role": "assistant",
                "tool_calls": [
                    {"id": "1", "function": {"name": "web_fetch", "arguments": '{"url":"https://a.com"}'}},
                    {"id": "2", "function": {"name": "web_fetch", "arguments": '{"url":"https://b.com"}'}},
                    {"id": "3", "function": {"name": "web_fetch", "arguments": '{"url":"https://c.com"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "1", "content": '{"error": "403"}'},
            {"role": "tool", "tool_call_id": "2", "content": '{"error": "timeout"}'},
            {"role": "tool", "tool_call_id": "3", "content": '{"error": "blocked"}'},
        ]
    }
    assert LoopGuard.consecutive_error_warning(state) == ("web_fetch", 3)
    assert LoopGuard.consecutive_error_warning(state) is None


def test_loop_guard_missing_deliverables(tmp_path):
    from app.runtime.loops import LoopGuard

    inst = "Please compute the result and write it to `answer.txt` and export summary to report.md."
    assert LoopGuard.missing_deliverables(inst, tmp_path) == ["answer.txt", "report.md"]
    (tmp_path / "answer.txt").write_text("42", encoding="utf-8")
    assert LoopGuard.missing_deliverables(inst, tmp_path) == ["report.md"]
    (tmp_path / "report.md").write_text("# Done", encoding="utf-8")
    assert LoopGuard.missing_deliverables(inst, tmp_path) == []


@pytest.mark.asyncio
async def test_batch_read_file_and_large_write_file_guard(tmp_path):
    from app.tools.builtin import Builtins

    settings = Settings(_env_file=None, workspace_dir=str(tmp_path))
    tools = Builtins(settings, None)
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta", encoding="utf-8")
    (tmp_path / "big.py").write_text("\n".join(f"x = {i}" for i in range(120)), encoding="utf-8")

    ctx = {}
    batch = await tools.read_file({"paths": ["a.txt", "b.txt", "big.py"]}, ctx)
    assert len(batch["files"]) == 3
    assert "alpha" in batch["files"][0]["content"]
    assert "beta" in batch["files"][1]["content"]

    with pytest.raises(ValueError, match="str_replace"):
        await tools.write_file({"path": "big.py", "content": "x = 1\n"}, ctx)

    res = await tools.write_file(
        {"path": "big.py", "content": "x = 1\n", "allow_large_overwrite": True}, ctx
    )
    assert res["path"] == "big.py"


def test_loop_guard_search_budget_exceeded():
    from app.runtime.loops import LoopGuard

    messages = []
    for i in range(12):
        messages.append(
            {
                "role": "assistant",
                "tool_calls": [{"id": f"s{i}", "function": {"name": "web_fetch", "arguments": "{}"}}],
            }
        )
        messages.append({"role": "tool", "tool_call_id": f"s{i}", "content": '{"url":"https://a.com"}'})
    next_call = {"id": "s12", "function": {"name": "web_fetch", "arguments": "{}"}}
    assert LoopGuard.search_budget_exceeded(messages, next_call, limit=12) is True
    non_search = {"id": "w1", "function": {"name": "write_file", "arguments": "{}"}}
    assert LoopGuard.search_budget_exceeded(messages, non_search, limit=12) is False



