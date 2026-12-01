import asyncio
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import Settings
from app.db.models import Task
from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall
from app.main import create_app


class TraceTestLLM:
    def __init__(self):
        self.calls = 0

    async def stream(self, agent, messages, tools):
        self.calls += 1
        await asyncio.sleep(0.02)
        has_tool = any(m["role"] == "tool" for m in messages)
        if agent.id == "manager" and not has_tool:
            resp = LLMResponse(
                content="开始委派",
                tool_calls=[
                    ToolCall(
                        "d1",
                        "dispatch_subtasks",
                        json.dumps(
                            {
                                "subtasks": [
                                    {
                                        "id": "sub1",
                                        "agent_id": "researcher",
                                        "title": "调研子任务",
                                        "instruction": "读取并总结",
                                    }
                                ]
                            }
                        ),
                    )
                ],
                usage=TokenUsage(120, 45),
            )
        elif agent.id == "researcher" and not has_tool:
            resp = LLMResponse(
                tool_calls=[ToolCall("ls1", "list_directory", json.dumps({"path": "."}))],
                usage=TokenUsage(80, 20),
            )
        else:
            resp = LLMResponse(content=f"{agent.id} 完成", usage=TokenUsage(90, 30))
        if resp.content:
            yield StreamChunk(delta=resp.content)
        yield StreamChunk(response=resp)


def wait_until(predicate, timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("等待超时")


def test_trace_and_audit_end_to_end_waterfall_and_redaction(tmp_path):
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'trace.db'}", workspace_dir=tmp_path / "ws")
    app = create_app(settings, llm=TraceTestLLM())
    with TestClient(app) as client:
        r = client.post("/api/rooms/default/messages", json={"content": "请调研并总结项目目录"})
        assert r.status_code == 202
        root_id = r.json()["task_id"]
        wait_until(lambda: app.state.db.get(Task, root_id).status == "done")

        # List traces
        traces = client.get("/api/traces?room_id=default").json()
        assert len(traces) >= 1
        top = next(item for item in traces if item["trace_id"] == root_id)
        assert top["child_count"] == 1
        assert top["span_count"] >= 5
        assert top["llm_ms"] > 0
        assert top["input_tokens"] > 0 and top["output_tokens"] > 0

        # Waterfall detail unifies parent manager + child researcher spans under one trace_id
        detail = client.get(f"/api/traces/{root_id}").json()
        assert detail["trace_id"] == root_id
        assert len(detail["tasks"]) == 2
        kinds = {s["kind"] for s in detail["spans"]}
        agents_seen = {s["agent_id"] for s in detail["spans"]}
        assert {"llm", "tool"} <= kinds
        assert {"manager", "researcher"} <= agents_seen
        assert all("offset_ms" in s and "duration_ms" in s for s in detail["spans"])

        # Audit log filtering + secret redaction
        app.state.orchestrator.tracer.record(
            room_id="default",
            task_id=root_id,
            agent_id="manager",
            kind="tool",
            name="custom_secret_test",
            detail={"api_key": "sk-secret-123", "safe": "ok"},
        )
        audit_tools = client.get("/api/audit?room_id=default&kind=tool").json()
        assert len(audit_tools) >= 2
        secret_row = next(row for row in audit_tools if row["name"] == "custom_secret_test")
        assert secret_row["detail"]["api_key"] == "***"
        assert secret_row["detail"]["safe"] == "ok"


def test_trace_ui_assets_exist():
    html = Path("D:/projects/my-multi-agent/app/static/index.html").read_text(encoding="utf-8")
    js = Path("D:/projects/my-multi-agent/app/static/traces.js").read_text(encoding="utf-8")
    for marker in ('id="trace-button"', 'id="trace-dialog"', "/static/traces.js"):
        assert marker in html
    for fn in ("loadTraces", "loadTraceDetail", "loadAudit", "openTraceForTask"):
        assert fn in js
