import asyncio
import subprocess

import httpx
import pytest

from app.db.models import Agent, Room, Task
from app.tools.builtin import Builtins
from app.tools.gateway import ToolGateway
from app.tools.git_ops import create_snapshot, restore_snapshot, git_status_and_diff
from app.main import create_app
from tests.conftest import MockLLM
from tests.test_orchestrator_isolation import until


async def test_bound_rooms_keep_concurrent_writes_isolated(settings, tmp_path):
    tools, gateway = Builtins(settings, None), ToolGateway()
    tools.register(gateway)
    agent = Agent(
        id="ops",
        name="ops",
        role="x",
        system_prompt="x",
        allowed_tools=["write_file", "create_directory"],
        permission_mode="full_access",
    )
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    await asyncio.gather(
        *[
            gateway.execute(
                agent, "write_file", {"path": "a.txt", "content": str(index)}, {"workspace_root": root}
            )
            for index, root in enumerate([first, second])
        ]
    )
    assert (first / "a.txt").read_text() == "0" and (second / "a.txt").read_text() == "1"
    assert not tools.path("a.txt").exists()
    with pytest.raises(PermissionError):
        await gateway.execute(
            agent, "write_file", {"path": "../escape", "content": "x"}, {"workspace_root": first}
        )
    with pytest.raises(PermissionError):
        await gateway.execute(
            agent, "create_directory", {"paths": [str(second / "escape")]}, {"workspace_root": first}
        )


async def test_repo_binding_injects_rules_and_downloads(settings, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "AGENTS.md").write_text("PROJECT_RULE", encoding="utf-8")
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            room = (
                await client.post("/api/rooms", json={"name": "bound", "workspace_path": str(repo)})
            ).json()
            task = await app.state.orchestrator.submit(room["id"], "创建文件")
            await until(lambda: app.state.db.get(Task, task.id).status == "done")
            messages = app.state.orchestrator.client.inputs[-1][1]
            assert "PROJECT_RULE" in str(messages[1:]) and "PROJECT_RULE" not in messages[0]["content"]
            assert (await client.get(f"/api/rooms/{room['id']}/files/AGENTS.md")).status_code == 200
            assert (
                await client.post("/api/rooms", json={"name": "bad", "workspace_path": "relative"})
            ).status_code == 422


def test_git_snapshot_preserves_index_head_and_untracked(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()

    def run(*args):
        return subprocess.check_output(["git", "-C", str(root), *args]).decode().strip()

    run("init")
    run("config", "user.name", "Test")
    run("config", "user.email", "test@local")
    (root / "a.txt").write_text("base\n")
    run("add", "a.txt")
    run("commit", "-m", "initial")
    head = run("rev-parse", "HEAD")
    (root / "a.txt").write_text("staged\n")
    run("add", "a.txt")
    index = (root / ".git/index").read_bytes()
    (root / "a.txt").write_text("working\n")
    (root / "new.txt").write_text("untracked\n")
    snapshot = create_snapshot(root, "safe")
    assert run("rev-parse", "HEAD") == head and (root / ".git/index").read_bytes() == index
    (root / "a.txt").write_text("changed\n")
    (root / ".gitignore").write_text("new.txt\n")
    (root / "new.txt").write_text("ignored newer content\n")
    (root / "later.txt").write_text("later")
    result = restore_snapshot(root, snapshot["id"])
    assert (root / "a.txt").read_text() == "working\n" and (root / "new.txt").read_text() == "untracked\n"
    assert not (root / "later.txt").exists()
    assert (root / ".git/index").read_bytes() == index and run("rev-parse", "HEAD") == head
    assert result["safety_snapshot"]["id"] != snapshot["id"] and git_status_and_diff(root)["is_git"]
    assert (
        run("show", "refs/workbench/snapshots/" + result["safety_snapshot"]["id"] + ":new.txt")
        == "ignored newer content"
    )


async def test_shell_cwd_is_relative_to_bound_root(settings, tmp_path, monkeypatch):
    root = tmp_path / "bound"
    root.mkdir()
    (root / "sub").mkdir()
    tools, gateway = Builtins(settings, None), ToolGateway()
    tools.register(gateway)
    agent = Agent(
        id="ops",
        name="ops",
        role="r",
        system_prompt="x",
        allowed_tools=["run_shell"],
        permission_mode="full_access",
    )
    seen = []

    async def run(self, command, **kwargs):
        seen.append((self.root, kwargs["cwd"]))
        return {"exit_code": 0, "output": "ok"}

    monkeypatch.setattr("app.tools.builtin.ShellRunner.run", run)
    await gateway.execute(agent, "run_shell", {"command": "test", "cwd": "sub"}, {"workspace_root": root})
    assert seen == [(root, root / "sub")]
    with pytest.raises(PermissionError):
        await gateway.execute(
            agent, "run_shell", {"command": "test", "cwd": "../escape"}, {"workspace_root": root}
        )


async def test_git_maintenance_rejects_active_tasks_and_new_submissions(settings, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    app = create_app(settings, MockLLM())
    async with app.router.lifespan_context(app):
        room = app.state.db.save(Room(name="repo", workspace_path=str(root)))
        app.state.db.save(
            Task(
                room_id=room.id, owner_agent="manager", title="active", description="x", status="in_progress"
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            assert (await client.post(f"/api/rooms/{room.id}/git/snapshot", json={})).status_code == 409
            app.state.orchestrator.workspace_maintenance.add(str(root))
            assert (
                await client.post(f"/api/rooms/{room.id}/messages", json={"content": "创建文件"})
            ).status_code == 429
