"""Bounded, lazy discovery of application and per-project SKILL.md files."""

from pathlib import Path
import re
from itertools import islice

import yaml


def discover_skills(workspace_root=None, project_root=None):
    base = Path(project_root or Path(__file__).resolve().parents[2])
    roots = [base / "skills"]
    if workspace_root:
        roots.append(Path(workspace_root) / ".skills")
    found = {}
    for folder in roots:
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            entries = list(islice(folder.iterdir(), 200))
        except OSError:
            continue
        for item in entries:
            source = item / "SKILL.md"
            if (
                item.is_symlink()
                or not source.is_file()
                or not source.resolve().is_relative_to(folder.resolve())
                or source.stat().st_size > 100000
            ):
                continue
            try:
                with source.open(encoding="utf-8") as stream:
                    text = stream.read(100001)
            except (OSError, UnicodeError):
                continue
            front = re.match(r"\A---\n(.*?)\n---(?:\n|$)", text, re.S)
            if len(text) > 100000 or not front:
                continue
            try:
                data = yaml.safe_load(front[1])
            except yaml.YAMLError:
                continue
            if not isinstance(data, dict):
                continue
            name = str(data.get("name") or item.name)
            if not re.fullmatch(r"[\w-]{1,80}", name):
                continue
            found[name] = {
                "name": name,
                "description": str(data.get("description", ""))[:500],
                "path": str(source.resolve()),
            }
    return sorted(found.values(), key=lambda row: row["name"])


def load_skill(name, workspace_root=None, project_root=None):
    item = next((row for row in discover_skills(workspace_root, project_root) if row["name"] == name), None)
    if not item:
        raise ValueError("技能不存在，请使用已安装技能目录中的名称")
    source = Path(item["path"])
    references = []
    for count, path in enumerate(source.parent.rglob("*")):
        if count >= 1000 or len(references) >= 100:
            break
        if (
            path.is_file()
            and not path.is_symlink()
            and path.resolve().is_relative_to(source.parent)
            and path != source
        ):
            references.append(str(path.relative_to(source.parent)))
    return {**item, "content": source.read_text(encoding="utf-8"), "references": references}
