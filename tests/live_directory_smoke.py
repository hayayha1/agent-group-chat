"""Optional real-provider timing check. Requires the locally running configured app.

Creates only unique directories under workspace/output, approves only those exact
paths, then removes its own temporary conversation and filesystem artifacts.
"""

import json
import shutil
import time
from pathlib import Path
from uuid import uuid4

import httpx


def main():
    client = httpx.Client(base_url="http://127.0.0.1:8000", timeout=30, trust_env=False)
    root = Path("workspace").resolve()
    relative = "output/perf-" + uuid4().hex[:10]
    paths = [relative + "/" + name for name in ["甲", "乙", "丙"]]
    room_id = None
    try:
        response = client.post("/api/rooms", json={"name": "目录性能验收", "agent_ids": ["manager"]})
        response.raise_for_status()
        room_id = response.json()["id"]
        started = time.perf_counter()
        response = client.post(
            f"/api/rooms/{room_id}/messages",
            json={
                "content": "在工作区一次创建这三个文件夹："
                + json.dumps(paths, ensure_ascii=False)
                + "。只需创建并简短确认。",
                "web_search": True,
            },
        )
        response.raise_for_status()
        task_id = response.json()["task_id"]
        deadline, decided = time.monotonic() + 150, set()
        while time.monotonic() < deadline:
            state = client.get(f"/api/rooms/{room_id}/state").json()
            task = next(t for t in state["tasks"] if t["id"] == task_id)
            for approval in state["approvals"]:
                if approval["status"] == "pending" and approval["id"] not in decided:
                    assert approval["tool_name"] == "create_directory"
                    allowed = {(root / path).resolve() for path in paths}
                    assert {(root / value).resolve() for value in approval["tool_args"]["paths"]} == allowed
                    client.post(
                        f"/api/approvals/{approval['id']}/decide", json={"approved": True}
                    ).raise_for_status()
                    decided.add(approval["id"])
            if task["status"] in {"done", "failed", "cancelled"}:
                break
            time.sleep(0.25)
        detail = client.get("/api/tasks/" + task_id).json()
        calls = [e["name"] for e in detail["progress_logs"] if e["type"] == "tool_call"]
        timing = [e["elapsed_ms"] for e in detail["progress_logs"] if e["type"] == "model_timing"]
        report = {
            "elapsed_seconds": round(time.perf_counter() - started, 3),
            "status": task["status"],
            "tool_calls": calls,
            "model_rounds": len(timing),
            "model_milliseconds": timing,
            "directories_verified": all((root / path).is_dir() for path in paths),
            "child_tasks": len([t for t in state["tasks"] if t["parent_id"] == task_id]),
            "checklist_steps": len(task["steps"]),
            "approvals": len(decided),
        }
        print(json.dumps(report), flush=True)
        assert task["status"] == "done" and report["directories_verified"]
        assert calls.count("create_directory") == 1 and not set(calls) - {
            "create_directory",
            "list_directory",
        }
        assert report["child_tasks"] == 0 and report["checklist_steps"] == 0
        Path("artifacts/direct-execution-benchmark.json").write_text(json.dumps(report, indent=2) + "\n")
    finally:
        if room_id:
            client.delete("/api/rooms/" + room_id).raise_for_status()
        target = (root / relative).resolve()
        if target.is_relative_to(root / "output") and target.name.startswith("perf-") and target.is_dir():
            shutil.rmtree(target)
        client.close()


if __name__ == "__main__":
    main()
