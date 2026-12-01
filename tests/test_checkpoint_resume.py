import asyncio
import json
from datetime import timedelta

from fastapi.testclient import TestClient

from app.config import Settings
from app.db.models import Task, now
from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall
from app.main import create_app


class ScriptedLLM:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def stream(self, agent, messages, tools):
        self.calls.append({"agent": agent.id, "messages": messages})
        resp = self.handler(agent, messages, len(self.calls) - 1)
        if isinstance(resp, Exception):
            raise resp
        if resp.content:
            yield StreamChunk(delta=resp.content)
        yield StreamChunk(response=resp)


def make_app(tmp_path, llm, **overrides):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        workspace_dir=tmp_path / "workspace",
        openai_api_key="test-key",
        **overrides,
    )
    return create_app(settings=settings, llm=llm)


def wait_for_status(client, task_id, expected, timeout=5.0):
    import time

    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        res = client.get(f"/api/tasks/{task_id}")
        assert res.status_code == 200
        last = res.json()
        if last["status"] in expected:
            return last
        time.sleep(0.03)
    raise AssertionError(f"Task {task_id} did not reach {expected}; last={last}")


def test_resume_after_api_429_preserves_checkpoint_and_skips_completed_tools(tmp_path):
    """Category 1: Transient 429 error fails cleanly; resuming continues from saved snapshot without re-running step 1."""
    turn = {"n": 0}

    def handler(agent, messages, _idx):
        turn["n"] += 1
        if turn["n"] == 1:
            return LLMResponse(
                tool_calls=[
                    ToolCall(
                        "call_write_1",
                        "write_file",
                        json.dumps({"path": "step1.txt", "content": "phase-1-data"}),
                    )
                ],
                usage=TokenUsage(10, 5),
            )
        if turn["n"] == 2:
            return RuntimeError("Error code: 429 - Too Many Requests")
        # On resume, tool result for call_write_1 is ALREADY in messages!
        tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "call_write_1"]
        assert len(tool_msgs) == 1
        return LLMResponse(content="已从断点继续并完成全部工作", usage=TokenUsage(10, 5))

    app = make_app(tmp_path, ScriptedLLM(handler))
    with TestClient(app) as client:
        # Allow write_file without approval for ops in full_access mode
        client.patch("/api/rooms/default", json={"permission_mode": "full_access"})
        res = client.post("/api/rooms/default/messages", json={"content": "@ops 写入 step1.txt 并汇总"})
        assert res.status_code == 202
        task_id = res.json()["task_id"]

        failed = wait_for_status(client, task_id, {"failed"})
        assert "429" in (failed["result"] or "")
        assert (tmp_path / "workspace" / "step1.txt").read_text(encoding="utf-8") == "phase-1-data"

        # Now resume via chat "继续" -> should resume the SAME task_id from checkpoint!
        res2 = client.post("/api/rooms/default/messages", json={"content": "继续刚才失败的任务"})
        assert res2.status_code == 202
        assert res2.json()["task_id"] == task_id

        done = wait_for_status(client, task_id, {"done"})
        assert "已从断点继续" in (done["result"] or "")
        assert done["resume_count"] == 1


def test_idempotent_receipt_prevents_duplicate_side_effect_execution(tmp_path):
    """Category 1: If a side-effect tool call already has a receipt, resume reuses it instead of re-executing."""
    def handler(agent, messages, idx):
        tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "dup_call_1"]
        assert len(tool_msgs) == 1
        assert "idempotent_reused" in tool_msgs[0]["content"]
        return LLMResponse(content="幂等校验通过，未重复写入", usage=TokenUsage(10, 5))

    app = make_app(tmp_path, ScriptedLLM(handler))
    with TestClient(app) as client:
        db = app.state.db
        task = db.save(
            Task(
                room_id="default",
                title="幂等测试任务",
                description="写入文件",
                owner_agent="ops",
                status="failed",
                tool_receipts=[
                    {
                        "call_id": "dup_call_1",
                        "tool": "write_file",
                        "ok": True,
                        "args_summary": {"path": "once.txt"},
                        "result_summary": "written once.txt",
                    }
                ],
                snapshot={
                    "goal": "写入文件",
                    "step": 1,
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0},
                    "messages": [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "写入文件"},
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "dup_call_1",
                                    "type": "function",
                                    "function": {
                                        "name": "write_file",
                                        "arguments": json.dumps({"path": "once.txt", "content": "SHOULD_NOT_RUN"}),
                                    },
                                }
                            ],
                        },
                    ],
                    "pending": [
                        {
                            "id": "dup_call_1",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps({"path": "once.txt", "content": "SHOULD_NOT_RUN"}),
                            },
                        }
                    ],
                },
            )
        )
        res = client.post(f"/api/tasks/{task.id}/resume", json={})
        assert res.status_code == 202
        done = wait_for_status(client, task.id, {"done"})
        assert "幂等校验通过" in (done["result"] or "")
        # File must NOT have been written again
        assert not (tmp_path / "workspace" / "once.txt").exists()


def test_crash_recovery_pauses_in_flight_side_effect_tool(tmp_path):
    """Category 1: Server crash during an in-flight side-effect tool pauses on recover() instead of blind replay."""
    def handler(agent, messages, _idx):
        tool_msgs = [m for m in messages if m.get("role") == "tool" and m.get("tool_call_id") == "shell_1"]
        assert len(tool_msgs) == 1
        assert "interrupted_before_completion" in tool_msgs[0]["content"]
        return LLMResponse(content="已收到中断提示并核实状态后完成", usage=TokenUsage(10, 5))

    app = make_app(tmp_path, ScriptedLLM(handler))
    with TestClient(app) as client:
        db = app.state.db
        orch = app.state.orchestrator
        task = db.save(
            Task(
                room_id="default",
                title="崩溃恢复测试",
                description="执行命令",
                owner_agent="ops",
                status="in_progress",
                snapshot={
                    "goal": "执行命令",
                    "step": 1,
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0},
                    "in_flight_tool": {"call_id": "shell_1", "name": "run_shell", "arguments": {"command": "echo hi"}},
                    "messages": [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "执行命令"},
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "shell_1",
                                    "type": "function",
                                    "function": {
                                        "name": "run_shell",
                                        "arguments": json.dumps({"command": "echo hi"}),
                                    },
                                }
                            ],
                        },
                    ],
                    "pending": [
                        {
                            "id": "shell_1",
                            "type": "function",
                            "function": {
                                "name": "run_shell",
                                "arguments": json.dumps({"command": "echo hi"}),
                            },
                        }
                    ],
                },
            )
        )
        asyncio.run(orch.recover())
        recovered = db.get(Task, task.id)
        assert recovered.status == "paused"
        assert "run_shell" in recovered.pause_reason

        res = client.post(f"/api/tasks/{task.id}/resume", json={})
        assert res.status_code == 202
        done = wait_for_status(client, task.id, {"done"})
        assert "已收到中断提示" in (done["result"] or "")


def test_manual_pause_and_resume_with_modified_requirement(tmp_path):
    """Category 2: User pauses a task, then quotes/resumes it with a modified requirement."""
    def handler(agent, messages, _idx):
        user_texts = [str(m.get("content", "")) for m in messages if m.get("role") == "user"]
        assert any("改成输出英文摘要" in t for t in user_texts)
        return LLMResponse(content="English summary completed from checkpoint.", usage=TokenUsage(10, 5))

    app = make_app(tmp_path, ScriptedLLM(handler))
    with TestClient(app) as client:
        db = app.state.db
        task = db.save(
            Task(
                room_id="default",
                title="长方案梳理",
                description="帮我梳理方案",
                owner_agent="researcher",
                status="in_progress",
                snapshot={
                    "goal": "帮我梳理方案",
                    "step": 2,
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                    "messages": [
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": "帮我梳理方案"},
                    ],
                    "pending": [],
                },
            )
        )
        p_res = client.post(f"/api/tasks/{task.id}/pause", json={"reason": "先开个会，稍后回来继续"})
        assert p_res.status_code == 200
        assert p_res.json()["task"]["status"] == "paused"

        # Quote the paused task and send modified requirement -> resumes in-place!
        r_res = client.post(
            "/api/rooms/default/messages",
            json={"content": "改成输出英文摘要", "reply_to_task_id": task.id},
        )
        assert r_res.status_code == 202
        assert r_res.json()["task_id"] == task.id

        done = wait_for_status(client, task.id, {"done"})
        assert "English summary" in (done["result"] or "")


def test_wait_for_event_webhook_and_file_upload_and_scheduled_wakeup(tmp_path):
    """Category 3: Active suspension via wait_for_event, woken by webhook, file upload, and scheduled wake_at."""
    def handler(agent, messages, _idx):
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if not tool_msgs:
            # Determine which event_key to wait for based on prompt
            goal = str(messages[-1].get("content", ""))
            if "支付" in goal:
                args = {"event_key": "payment:order_99", "reason": "等待第三方支付回调"}
            elif "上传" in goal:
                args = {"event_key": "upload:dataset", "reason": "等待用户上传数据文件"}
            else:
                args = {"event_key": "schedule:tomorrow", "reason": "等待定时唤醒", "delay_seconds": 60}
            return LLMResponse(
                tool_calls=[ToolCall("wait_1", "wait_for_event", json.dumps(args))],
                usage=TokenUsage(10, 5),
            )
        return LLMResponse(content="收到外部事件并完成：" + tool_msgs[-1]["content"][:120], usage=TokenUsage(10, 5))

    app = make_app(tmp_path, ScriptedLLM(handler))
    with TestClient(app) as client:
        # 1) Webhook callback wakeup
        res1 = client.post("/api/rooms/default/messages", json={"content": "@ops 处理订单并等待支付回调"})
        t1 = res1.json()["task_id"]
        w1 = wait_for_status(client, t1, {"waiting_event"})
        assert w1["wait_event"]["event_key"] == "payment:order_99"

        hook = client.post("/api/events/payment:order_99", json={"payload": {"paid": True, "amount": 199}})
        assert hook.status_code == 202
        assert t1 in hook.json()["woken_task_ids"]
        d1 = wait_for_status(client, t1, {"done"})
        assert "199" in (d1["result"] or "")

        # 2) File upload auto-wake
        res2 = client.post("/api/rooms/default/messages", json={"content": "@ops 等待用户上传文件后分析"})
        t2 = res2.json()["task_id"]
        wait_for_status(client, t2, {"waiting_event"})

        up = client.post(
            "/api/rooms/default/attachments",
            files={"file": ("sales.csv", b"a,b\n1,2\n", "text/csv")},
        )
        assert up.status_code == 201
        d2 = wait_for_status(client, t2, {"done"})
        assert "sales.csv" in (d2["result"] or "")

        # 3) Scheduled / cross-day wakeup via TriggerScheduler.tick()
        res3 = client.post("/api/rooms/default/messages", json={"content": "@ops 稍后定时继续巡检"})
        t3 = res3.json()["task_id"]
        w3 = wait_for_status(client, t3, {"waiting_event"})
        assert w3["wait_event"]["wake_at"] is not None

        asyncio.run(app.state.scheduler.tick(at=now() + timedelta(seconds=120)))
        d3 = wait_for_status(client, t3, {"done"})
        assert "scheduled_wakeup" in (d3["result"] or "")


def test_max_steps_resume_grants_extra_steps_budget(tmp_path):
    """Category 1: Hitting max_steps fails cleanly, and resume grants extra step budget to finish."""
    count = {"n": 0}

    def handler(agent, messages, _idx):
        count["n"] += 1
        if count["n"] <= 2:
            return LLMResponse(
                tool_calls=[ToolCall(f"ls_{count['n']}", "list_directory", json.dumps({"path": "."}))],
                usage=TokenUsage(10, 5),
            )
        return LLMResponse(content="追加步数后顺利完成", usage=TokenUsage(10, 5))

    app = make_app(tmp_path, ScriptedLLM(handler), max_workflow_steps=2)
    with TestClient(app) as client:
        res = client.post("/api/rooms/default/messages", json={"content": "@ops 检查工作区目录"})
        tid = res.json()["task_id"]
        failed = wait_for_status(client, tid, {"failed"})
        assert "最大执行步数" in (failed["result"] or "")

        r = client.post(f"/api/tasks/{tid}/resume", json={"extra_steps": 5})
        assert r.status_code == 202
        done = wait_for_status(client, tid, {"done"})
        assert "追加步数后顺利完成" in (done["result"] or "")
