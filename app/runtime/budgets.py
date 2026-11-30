"""Bounded model-facing tool results with safe, lossless workspace artifacts."""

import json
import re
from pathlib import Path
from uuid import uuid4


def tool_content(result, call_id, workspace_dir=None, max_chars=20000):
    serialized = json.dumps(result, ensure_ascii=False, default=str)
    if len(serialized) <= max_chars:
        return serialized
    location = "未配置落盘目录"
    if workspace_dir is not None:
        root = Path(workspace_dir).resolve()
        name = (re.sub(r"[^a-zA-Z0-9_-]", "_", call_id)[:60] or "call") + "_" + uuid4().hex[:12] + ".txt"
        folder = root / ".tool_artifacts"
        try:
            if not folder.resolve().is_relative_to(root):
                raise PermissionError("artifact directory outside workspace")
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            if not target.resolve().is_relative_to(root):
                raise PermissionError("artifact outside workspace")
            target.write_text(serialized, encoding="utf-8")
            location = f"完整内容已保存至 .tool_artifacts/{name}，如需细节请用 read_file 分段读取"
        except (OSError, PermissionError):
            location = "完整内容未能安全落盘，请缩小工具查询范围"
    notice = f"\n... [输出共 {len(serialized)} 字符，已截断；{location}] ...\n"
    budget = max(0, max_chars - len(notice))
    head = int(budget * 2 / 3)
    return serialized[:head] + notice + serialized[-(budget - head) :] if budget else notice[:max_chars]
