"""Parse and validate bounded multi-file patches before any filesystem mutation."""

import difflib
import re


def parse_patch(text):
    if len(text) > 1_000_000:
        raise ValueError("补丁超过 1MB")
    lines = text.splitlines()
    files, current = [], None
    codex = bool(lines and lines[0] == "*** Begin Patch")
    if codex and (not lines or lines[-1] != "*** End Patch"):
        raise ValueError("补丁缺少 End Patch")
    index = 1 if codex else 0
    while index < len(lines):
        line = lines[index]
        if line == "*** End Patch":
            break
        match = re.fullmatch(r"\*\*\* (Update|Add|Delete) File: (.+)", line) if codex else None
        if match:
            current = {
                "path": match[2],
                "action": {"Update": "updated", "Add": "added", "Delete": "deleted"}[match[1]],
                "hunks": [],
            }
            files.append(current)
        elif not codex and line.startswith("--- "):
            old = line[4:].split("\t", 1)[0]
            index += 1
            if index >= len(lines) or not lines[index].startswith("+++ "):
                raise ValueError("补丁缺少目标文件路径")
            new = lines[index][4:].split("\t", 1)[0]

            def clean(value):
                return value[2:] if value.startswith(("a/", "b/")) else value

            if old != "/dev/null" and new != "/dev/null" and clean(old) != clean(new):
                raise ValueError("暂不支持补丁重命名，请分别新增和删除")
            current = {
                "path": clean(old if new == "/dev/null" else new),
                "action": "added" if old == "/dev/null" else "deleted" if new == "/dev/null" else "updated",
                "hunks": [],
            }
            files.append(current)
        elif current and line.startswith("@@"):
            header = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if not codex and not header:
                raise ValueError("无效的 Unified Diff hunk")
            current["hunks"].append(
                {
                    "start": int(header[1]) - 1 if header else None,
                    "lines": [],
                    "counts": (int(header[2] or 1), int(header[4] or 1)) if header else None,
                }
            )
        elif current and line.startswith(("+", "-", " ")):
            if not current["hunks"]:
                if not codex or current["action"] != "added":
                    raise ValueError("补丁内容缺少 hunk")
                current["hunks"].append({"start": None, "lines": [], "counts": None})
            current["hunks"][-1]["lines"].append(line)
        elif line.startswith("\\ No newline") or line == "*** End of File":
            pass
        elif line.startswith("diff --git ") or line.startswith("index ") or not line:
            pass
        else:
            raise ValueError("不支持或无效的补丁语法")
        index += 1
    if not files or len(files) > 100:
        raise ValueError("补丁须包含 1–100 个文件")
    return files


def apply_to_text(old, change):
    if change["action"] == "deleted" and not change["hunks"]:
        return None
    original = old.splitlines()
    lines, delta, last_end = list(original), 0, -1
    for hunk in change["hunks"]:
        before = [line[1:] for line in hunk["lines"] if line[:1] in {" ", "-"}]
        after = [line[1:] for line in hunk["lines"] if line[:1] in {" ", "+"}]
        if hunk["counts"] and hunk["counts"] != (len(before), len(after)):
            raise ValueError("hunk 行数与头部不符")
        if hunk["start"] is not None:
            at = max(0, hunk["start"]) + delta
            if at < last_end or lines[at : at + len(before)] != before:
                raise ValueError("补丁上下文不匹配，未修改任何文件")
        else:
            matches = [i for i in range(len(lines) - len(before) + 1) if lines[i : i + len(before)] == before]
            if len(matches) != 1:
                raise ValueError("补丁上下文不存在或不唯一")
            at = matches[0]
        lines[at : at + len(before)] = after
        delta += len(after) - len(before)
        last_end = at + len(after)
    if change["action"] == "deleted":
        if lines:
            raise ValueError("删除补丁未覆盖完整文件")
        return None
    return "\n".join(lines) + ("\n" if lines and (old.endswith("\n") or change["action"] == "added") else "")


def diff_text(path, old, new):
    return "".join(
        difflib.unified_diff(
            old.splitlines(True), (new or "").splitlines(True), fromfile="a/" + path, tofile="b/" + path
        )
    )[:12000]
