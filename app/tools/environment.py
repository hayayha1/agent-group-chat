"""Small, factual runtime context; no model calls or environment secret disclosure."""

import os
import platform
from pathlib import Path


def desktop_path():
    if os.name == "nt":
        import ctypes

        value = ctypes.create_unicode_buffer(32768)
        # Windows Shell resolves user redirection (including OneDrive/localized desktop).
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, value) == 0 and value.value:
            return Path(value.value)
        return None
    if platform.system() == "Darwin":
        return Path.home() / "Desktop"
    config = Path.home() / ".config/user-dirs.dirs"
    try:
        for line in config.read_text(encoding="utf-8").splitlines():
            if line.startswith('XDG_DESKTOP_DIR="') and line.endswith('"'):
                value = line.split('"', 2)[1].replace("$HOME", str(Path.home()))
                if Path(value).is_absolute():
                    return Path(value)
    except OSError:
        pass
    candidate = Path.home() / "Desktop"
    return candidate if candidate.is_dir() else None


def runtime_environment(workspace):
    desktop = desktop_path()
    return {
        "os": platform.system(),
        "shell": "cmd.exe" if os.name == "nt" else "/bin/sh",
        "workspace": str(Path(workspace).resolve()),
        "home": str(Path.home()),
        "desktop": str(desktop) if desktop else None,
    }


_PROJECT_CACHE = {}


def project_context(workspace_root):
    import time
    from pathlib import Path
    from app.tools.git_ops import git

    root = Path(workspace_root).resolve()
    cached = _PROJECT_CACHE.get(str(root))
    if cached and time.monotonic() - cached[0] < 2:
        return cached[1]
    started = time.monotonic()
    tree = []
    rules = {}
    skip = {".git", "node_modules", ".venv", "__pycache__"}
    for item in root.iterdir():
        if len(tree) >= 100 or time.monotonic() - started > 0.05:
            break
        if item.name in skip or item.is_symlink():
            continue
        tree.append(item.name + ("/" if item.is_dir() else ""))
        if item.is_dir():
            for child in item.iterdir():
                if len(tree) >= 100 or time.monotonic() - started > 0.05:
                    break
                if child.name not in skip and not child.is_symlink():
                    tree.append(item.name + "/" + child.name)
    for name in ("AGENTS.md", "CLAUDE.md", "CODEX_PLAN.md"):
        path = root / name
        if path.is_file() and path.resolve().is_relative_to(root):
            with path.open(encoding="utf-8", errors="replace") as source:
                rules[name] = source.read(8000)
    try:
        status = {
            "is_git": git(root, "rev-parse", "--is-inside-work-tree").strip() == "true",
            "branch": git(root, "branch", "--show-current").strip(),
            "dirty_files": git(root, "status", "--short").splitlines()[:30],
        }
    except (OSError, ValueError):
        status = {"is_git": False, "branch": "", "dirty_files": []}
    result = {
        "tree": tree,
        "rules": rules,
        "git": {
            "is_git": status["is_git"],
            "branch": status["branch"],
            "dirty_files": status["dirty_files"][:30],
        },
    }

    if len(_PROJECT_CACHE) >= 64:
        _PROJECT_CACHE.pop(next(iter(_PROJECT_CACHE)))
    _PROJECT_CACHE[str(root)] = (time.monotonic(), result)
    return result
