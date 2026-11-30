"""Optional live regression: export a CSV and search GitHub in one request.

Uses a configured local server. Only an exact temporary workspace file can be
approved, and all temporary artifacts/conversations are removed afterwards.
"""

import json
import shutil
import time
from pathlib import Path
from uuid import uuid4

import httpx


def main():
    client = httpx.Client(base_url="http://127.0.0.1:8000", timeout=30, trust_env=False)
    root = Path("workspace/output").resolve()
    folder = root / ("tool-check-" + uuid4().hex[:8])
    folder.mkdir(parents=True)
    target, room_id = folder / "课程.csv", None
    try:
        config = client.get("/api/search/config").json()
        assert config["provider"] == "tavily" and config["has_api_key"]
        response = client.post("/api/rooms", json={"name": "工具综合验收", "agent_ids": ["manager"]})
        response.raise_for_status()
        room_id = response.json()["id"]
        content = (
            "把课表导出一个csv放在绝对路径："
            + str(target)
            + "。内容为两列：星期,课程；两条数据：周一,数学；周二,英语。CSV用UTF-8 with BOM。"
            "另我要做AI互动剧本游戏，帮我去github上找类似的开源项目，搜索一次，给出1个真实仓库链接即可。"
            "直接执行这两件事，不派单，不运行Shell，不改其他文件，完成后简短汇报。"
        )
        started = time.monotonic()
        response = client.post(f"/api/rooms/{room_id}/messages", json={"content": content})
        response.raise_for_status()
        task_id, decisions = response.json()["task_id"], set()
        print("combined_export_and_search_started", flush=True)
        while time.monotonic() - started < 180:
            state = client.get(f"/api/rooms/{room_id}/state").json()
            task = next(t for t in state["tasks"] if t["id"] == task_id)
            for approval in state["approvals"]:
                if approval["status"] == "pending" and approval["id"] not in decisions:
                    name = approval["tool_name"]
                    args = approval["tool_args"]
                    workspace = Path("workspace").resolve()
                    if name in {"write_local_file", "write_file", "read_file"}:
                        assert (workspace / args["path"]).resolve() == target, name
                    elif name == "create_directory":
                        assert all((workspace / p).resolve().is_relative_to(folder) for p in args["paths"]), (
                            name
                        )
                    else:
                        assert name in {"plan_steps", "update_step", "web_search"}, name
                    client.post(
                        f"/api/approvals/{approval['id']}/decide", json={"approved": True}
                    ).raise_for_status()
                    decisions.add(approval["id"])
            if task["status"] in {"done", "failed", "cancelled"}:
                break
            time.sleep(0.4)
        logs = client.get("/api/tasks/" + task_id).json()["progress_logs"]
        calls = [e["name"] for e in logs if e["type"] == "tool_call"]
        errors = [
            e["result"]["error"]
            for e in logs
            if e["type"] == "tool_result" and isinstance(e.get("result"), dict) and e["result"].get("error")
        ]
        report = {
            "status": task["status"],
            "intent": task["intent"],
            "mode": task["execution_mode"],
            "elapsed_seconds": round(time.monotonic() - started, 2),
            "tools": calls,
            "tool_error_count": len(errors),
            "csv_exists": target.is_file(),
            "csv_has_bom": target.is_file() and target.read_bytes().startswith(b"\xef\xbb\xbf"),
            "search_used": "web_search" in calls,
        }
        print(json.dumps(report), flush=True)
        assert (
            report["status"] == "done" and report["csv_has_bom"] and report["search_used"] and not errors
        ), errors
        Path("artifacts/tool-routing-check.json").write_text(json.dumps(report, indent=2) + "\n")
    finally:
        if room_id:
            client.delete("/api/rooms/" + room_id).raise_for_status()
        if folder.resolve().is_relative_to(root) and folder.name.startswith("tool-check-"):
            shutil.rmtree(folder)
        client.close()


if __name__ == "__main__":
    main()
