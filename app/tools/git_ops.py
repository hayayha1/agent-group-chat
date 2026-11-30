"""Git operations use argv only and a temporary index; the user's index/history stay intact."""

import os
import re
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4


def git(root, *args, env=None, limit=100000):
    options = {
        **{key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    if env:
        options.update(env)
    process = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(root), *args],
        env=options,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
    )
    if process.returncode:
        raise ValueError(process.stderr.decode("utf-8", errors="replace")[:1000] or "Git 操作失败")
    return process.stdout[:limit].decode("utf-8", errors="replace")


def repo_root(root):
    root = Path(root).resolve()
    top = Path(git(root, "rev-parse", "--show-toplevel").strip()).resolve()
    if top != root:
        raise ValueError("请绑定 Git 仓库根目录，不能在父仓库的子目录管理快照")
    return root


def git_status_and_diff(root):
    try:
        root = repo_root(root)
        try:
            diff = git(root, "diff", "--no-ext-diff", "--no-textconv", "HEAD", "--", limit=100000)
        except ValueError:
            diff = git(root, "diff", "--no-ext-diff", "--no-textconv", "--cached", "--", limit=100000)
        return {
            "is_git": True,
            "branch": git(root, "branch", "--show-current").strip(),
            "dirty_files": git(root, "status", "--short").splitlines()[:100],
            "diff": diff,
            "snapshots": [
                {
                    "id": line.split(" ", 1)[0].rsplit("/", 1)[-1],
                    "label": line.split(" ", 1)[1] if " " in line else "",
                }
                for line in git(
                    root,
                    "for-each-ref",
                    "--sort=-creatordate",
                    "--format=%(refname) %(subject)",
                    "refs/workbench/snapshots/",
                ).splitlines()[:100]
            ],
        }
    except (ValueError, FileNotFoundError):
        return {"is_git": False, "branch": "", "dirty_files": [], "diff": "", "snapshots": []}


def create_snapshot(root, label="手动快照", force_paths=()):
    root = repo_root(root)
    with tempfile.TemporaryDirectory(prefix="workbench-index-") as folder:
        env = {
            "GIT_INDEX_FILE": str(Path(folder) / "index"),
            "GIT_AUTHOR_NAME": "Workbench",
            "GIT_AUTHOR_EMAIL": "local@workbench",
            "GIT_COMMITTER_NAME": "Workbench",
            "GIT_COMMITTER_EMAIL": "local@workbench",
        }
        try:
            git(root, "read-tree", "HEAD", env=env)
        except ValueError:
            git(root, "read-tree", "--empty", env=env)
        git(root, "add", "-A", "--", ".", env=env)
        existing = [name for name in force_paths if (root / name).is_file()]
        for index in range(0, len(existing), 100):
            git(root, "add", "-f", "--", *existing[index : index + 100], env=env)
        tree = git(root, "write-tree", env=env).strip()
        commit = git(root, "commit-tree", tree, "-m", str(label)[:200], env=env).strip()
        id_ = uuid4().hex
        git(root, "update-ref", "refs/workbench/snapshots/" + id_, commit)
    return {"id": id_, "label": str(label)[:200]}


def restore_snapshot(root, snapshot_id):
    if not re.fullmatch(r"[a-f0-9]{32}", snapshot_id):
        raise ValueError("无效快照 ID")
    root = repo_root(root)
    ref = "refs/workbench/snapshots/" + snapshot_id
    git(root, "rev-parse", "--verify", ref)
    entries = git(root, "ls-tree", "-r", "-z", ref, limit=1000000)
    if entries and not entries.endswith("\0"):
        raise ValueError("快照文件目录过大，未执行回滚")
    paths = []
    for entry in entries.split("\0"):
        if not entry:
            continue
        metadata, line = entry.split("\t", 1)
        paths.append(line)
        target = (root / line).resolve()
        if not target.is_relative_to(root):
            raise PermissionError("快照包含越界路径或外部链接")
        if metadata.startswith("120000"):
            link = git(root, "cat-file", "blob", metadata.split()[2]).strip()
            if not ((root / line).parent / link).resolve().is_relative_to(root):
                raise PermissionError("快照链接指向项目外部")
        if target.is_dir():
            raise ValueError("快照目标与现有目录冲突，请先手动整理目录")
    safety = create_snapshot(root, "回滚前保护快照", paths)
    with tempfile.TemporaryDirectory(prefix="workbench-restore-") as folder:
        env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        git(root, "read-tree", "refs/workbench/snapshots/" + safety["id"], env=env)
        git(root, "read-tree", "--reset", "-u", ref, env=env)
    return {"restored": snapshot_id, "safety_snapshot": safety}
