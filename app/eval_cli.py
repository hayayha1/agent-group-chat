from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from app.config import Settings
from app.db.database import Database
from app.db.models import AuditSpan, Room, Task
from app.db.seed import seed
from app.llm.client import OpenAICompatibleClient
from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall
from app.runtime.orchestrator import Orchestrator, SUSPENDED, TERMINAL
from app.tools.builtin import Builtins
from app.tools.gateway import ToolGateway
from app.tools.orchestrator_tools import register_dispatch


class NullWS:
    """No-op WebSocket manager for headless CLI runs."""

    async def broadcast(self, room_id, payload):
        return None

    async def broadcast_all(self, payload):
        return None


class MockEvalClient:
    """Deterministic offline LLM client for --mock smoke/integration runs."""

    def __init__(self, tool_name: str | None = None, tool_args: dict | None = None):
        self.tool_name = tool_name
        self.tool_args = tool_args or {}
        self.calls = 0

    async def stream(self, agent, messages, tools=None):
        self.calls += 1
        if self.calls == 1 and self.tool_name:
            call = ToolCall(
                id="call_mock_1",
                name=self.tool_name,
                arguments=json.dumps(self.tool_args, ensure_ascii=False),
            )
            yield StreamChunk(
                response=LLMResponse(
                    content="",
                    tool_calls=[call],
                    usage=TokenUsage(prompt_tokens=120, completion_tokens=24, cached_tokens=60),
                )
            )
            return
        yield StreamChunk(
            response=LLMResponse(
                content="Headless evaluation completed.",
                tool_calls=[],
                usage=TokenUsage(prompt_tokens=160, completion_tokens=18, cached_tokens=120),
            )
        )


def _summarize_spans(db: Database, trace_id: str) -> dict:
    spans = db.list(AuditSpan, AuditSpan.trace_id == trace_id)
    llm_spans = [s for s in spans if s.kind == "llm"]
    tool_spans = [s for s in spans if s.kind == "tool"]
    prompt_tokens = sum(s.input_tokens for s in llm_spans)
    completion_tokens = sum(s.output_tokens for s in llm_spans)
    cached_tokens = 0
    for s in llm_spans:
        if isinstance(s.detail, dict):
            raw_cached = s.detail.get("cached_tokens", 0)
            if isinstance(raw_cached, (int, float)):
                cached_tokens += int(raw_cached)
    cache_hit_rate = round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0
    return {
        "span_count": len(spans),
        "llm_calls": len(llm_spans),
        "tool_calls": len(tool_spans),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cache_hit_rate": cache_hit_rate,
        "tools_executed": [
            {"name": s.name, "status": s.status, "duration_ms": s.duration_ms} for s in tool_spans
        ],
    }


async def run_eval_task(
    instruction: str,
    workspace: str | Path,
    *,
    db_path: str | Path | None = None,
    max_steps: int | None = None,
    shell_timeout: int | None = None,
    timeout: float | None = 0.0,
    model: str | None = None,
    web_search: bool = False,
    output_path: str | Path | None = None,
    env_file: str = ".env",
    client_override=None,
) -> dict:
    started = perf_counter()
    workspace_path = Path(workspace).resolve()
    workspace_path.mkdir(parents=True, exist_ok=True)

    settings_kwargs = {"workspace_dir": str(workspace_path)}
    if web_search:
        settings_kwargs["web_trust_env"] = True
    if max_steps is not None:
        settings_kwargs["max_workflow_steps"] = max_steps
    if shell_timeout is not None:
        settings_kwargs["shell_timeout"] = shell_timeout
    if model:
        settings_kwargs["openai_model"] = model

    settings = Settings(_env_file=env_file if Path(env_file).exists() else None, **settings_kwargs)

    tmp_dir = None
    db = None
    if db_path is None:
        tmp_dir = tempfile.TemporaryDirectory(prefix="eval_cli_", ignore_cleanup_errors=True)
        resolved_db = Path(tmp_dir.name) / "eval.db"
    else:
        resolved_db = Path(db_path).resolve()
        resolved_db.parent.mkdir(parents=True, exist_ok=True)

    try:
        db = Database(f"sqlite:///{resolved_db.as_posix()}")
        db.init()
        seed(db)

        room_id = f"eval-{uuid4().hex[:8]}"
        db.save(
            Room(
                id=room_id,
                name="Headless Eval",
                workspace_path=str(workspace_path),
                permission_mode="full_access",
                web_search_enabled=web_search,
                system_prompt=(
                    "You are running in unattended headless evaluation mode. "
                    "Execute the task directly in the workspace without asking clarifying questions."
                ),
            )
        )

        client = client_override or OpenAICompatibleClient(settings)
        gateway = ToolGateway()
        Builtins(settings, client).register(gateway)
        ws = NullWS()
        orchestrator = Orchestrator(db, settings, client, gateway, ws)
        register_dispatch(gateway, orchestrator)

        task = await orchestrator.submit(room_id, instruction)
        deadline = perf_counter() + timeout if (timeout is not None and timeout > 0) else None
        final_task = None
        report: dict | None = None
        try:
            while True:
                current = db.get(Task, task.id)
                if current.status in TERMINAL:
                    final_task = current
                    break
                if current.status in SUSPENDED:
                    await orchestrator.finish(
                        task.id,
                        "failed",
                        f"Headless run suspended with status={current.status}",
                    )
                    final_task = db.get(Task, task.id)
                    break
                if deadline is not None and perf_counter() >= deadline:
                    await orchestrator.finish(task.id, "failed", f"Headless run timed out after {timeout}s")
                    final_task = db.get(Task, task.id)
                    break
                await asyncio.sleep(0.25)
        finally:
            final_task = final_task or db.get(Task, task.id)
            duration_ms = round((perf_counter() - started) * 1000)
            trace_summary = _summarize_spans(db, final_task.id)
            snapshot_usage = (final_task.snapshot or {}).get("usage", {})
            prompt_tokens = trace_summary["prompt_tokens"] or int(snapshot_usage.get("prompt_tokens", 0) or 0)
            completion_tokens = trace_summary["completion_tokens"] or int(
                snapshot_usage.get("completion_tokens", 0) or 0
            )
            cached_tokens = trace_summary["cached_tokens"] or int(snapshot_usage.get("cached_tokens", 0) or 0)
            cache_hit_rate = round(cached_tokens / prompt_tokens, 4) if prompt_tokens > 0 else 0.0

            report = {
                "task_id": final_task.id,
                "room_id": room_id,
                "status": final_task.status,
                "duration_ms": duration_ms,
                "model": settings.openai_model,
                "workspace": str(workspace_path),
                "result": final_task.result,
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cached_tokens": cached_tokens,
                    "cache_hit_rate": cache_hit_rate,
                },
                "trace": trace_summary,
            }
            if output_path:
                out_file = Path(output_path)
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        return report
    finally:
        if db is not None and hasattr(db, "engine"):
            db.engine.dispose()
        if tmp_dir is not None:
            tmp_dir.cleanup()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Headless evaluation CLI for my-multi-agent.")
    parser.add_argument("-i", "--instruction", required=True, help="Task instruction to execute.")
    parser.add_argument("-w", "--workspace", default=".", help="Workspace directory path.")
    parser.add_argument("--db-path", default=None, help="Optional SQLite DB path (defaults to temp file).")
    parser.add_argument("--max-steps", type=int, default=None, help="Override max_workflow_steps.")
    parser.add_argument("--shell-timeout", type=int, default=None, help="Override shell_timeout (seconds).")
    parser.add_argument(
        "--timeout",
        type=float,
        default=0.0,
        help="Overall task timeout in seconds (0 means no internal limit).",
    )
    parser.add_argument("--model", default=None, help="Override OPENAI_MODEL.")
    parser.add_argument("--web-search", action="store_true", help="Enable web_search / fetch_url tools.")
    parser.add_argument("--mock", action="store_true", help="Use deterministic mock LLM client.")
    parser.add_argument("--output", default=None, help="Optional JSON output file path.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    client_override = MockEvalClient() if args.mock else None
    report = asyncio.run(
        run_eval_task(
            args.instruction,
            args.workspace,
            db_path=args.db_path,
            max_steps=args.max_steps,
            shell_timeout=args.shell_timeout,
            timeout=args.timeout,
            model=args.model,
            web_search=args.web_search,
            output_path=args.output,
            client_override=client_override,
        )
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    print(payload)
    return 0 if report["status"] == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
