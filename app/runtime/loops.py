"""Run-scoped call/result fingerprints, reconstructed from persisted checkpoints.

Following DeerFlow's guard: changed results count as progress; tool IDs and JSON key
order do not. Warnings are inserted only after all tool results, preserving pairing.
"""

import hashlib
import json
import re
from collections import Counter
from pathlib import Path


class LoopGuard:
    window = 20
    warn = 3
    limit = 5

    @staticmethod
    def call_key(call):
        function = call["function"]
        try:
            args = json.loads(function["arguments"])
        except (ValueError, TypeError):
            args = function["arguments"]
        return json.dumps([function["name"], args], sort_keys=True, ensure_ascii=False)

    @classmethod
    def history(cls, messages):
        calls, history = {}, []
        for message in messages:
            for call in message.get("tool_calls", []):
                calls[call["id"]] = cls.call_key(call)
            if message["role"] == "tool" and message.get("tool_call_id") in calls:
                content = message.get("content", "")
                try:
                    content = json.dumps(json.loads(content), sort_keys=True, ensure_ascii=False)
                except (ValueError, TypeError):
                    pass
                result = hashlib.sha256(content.encode()).hexdigest()
                history.append((calls[message["tool_call_id"]], result))
        return history[-cls.window :]

    @classmethod
    def blocked(cls, messages, call):
        history = cls.history(messages)
        key = cls.call_key(call)
        previous = [item for item in history if item[0] == key]
        return bool(previous and Counter(history)[previous[-1]] >= cls.limit)

    @classmethod
    def warning(cls, state):
        history = cls.history(state["messages"])
        if not history or Counter(history)[history[-1]] < cls.warn:
            return False
        marker = hashlib.sha256(repr(history[-1]).encode()).hexdigest()
        warned = state.setdefault("loop_warned", [])
        if marker in warned:
            return False
        state["loop_warned"] = [*warned[-19:], marker]
        return True

    @classmethod
    def file_edit_warning(cls, state, threshold=5):
        """Warn once per file path when the agent repeatedly edits the same file."""
        edit_tools = {"write_file", "write_local_file", "str_replace"}
        counts = Counter()
        for message in state.get("messages", []):
            for call in message.get("tool_calls", []):
                name = call.get("function", {}).get("name")
                if name not in edit_tools:
                    continue
                try:
                    args = json.loads(call["function"].get("arguments", "{}"))
                except (ValueError, TypeError):
                    continue
                path = str(args.get("path") or "").strip()
                if path:
                    counts[path] += 1
        warned = set(state.get("file_churn_warned", []))
        for path, count in counts.items():
            if count >= threshold and path not in warned:
                state["file_churn_warned"] = [*state.get("file_churn_warned", []), path]
                return path, count
        return None

    @classmethod
    def search_churn_warning(cls, state, threshold=5):
        """Warn once when a run accumulates too many web_search/web_fetch calls."""
        if state.get("search_churn_warned"):
            return 0
        count = cls.search_call_count(state.get("messages", []))
        if count >= threshold:
            state["search_churn_warned"] = True
            return count
        return 0

    @classmethod
    def search_call_count(cls, messages) -> int:
        count = 0
        for message in messages:
            for call in message.get("tool_calls", []):
                if call.get("function", {}).get("name") in {"web_search", "web_fetch"}:
                    count += 1
        return count

    @classmethod
    def search_budget_exceeded(cls, messages, call, limit=12) -> bool:
        """Hard-cap web_search/web_fetch calls per run to prevent runaway search loops."""
        name = call.get("function", {}).get("name")
        if name not in {"web_search", "web_fetch"}:
            return False
        # Subtract 1 if this call is already present in the last assistant message.
        executed = 0
        search_ids = set()
        for message in messages:
            for item in message.get("tool_calls", []):
                if item.get("function", {}).get("name") in {"web_search", "web_fetch"} and item.get("id"):
                    search_ids.add(item["id"])
            if message.get("role") == "tool" and message.get("tool_call_id") in search_ids:
                executed += 1
        return executed >= limit

    @classmethod
    def needs_continuation_nudge(cls, state, response_text: str) -> bool:
        """Detect premature stop where the model announces the next tool action without emitting tool_calls."""
        if state.get("continuation_nudges", 0) >= 1:
            return False
        text = (response_text or "").strip()
        if not text or len(text) > 200:
            return False
        if any(q in text for q in ("?", "？", "请提供", "请确认", "是否需要", "无法继续", "失败")):
            return False
        called_tools = []
        for message in state.get("messages", []):
            for call in message.get("tool_calls", []):
                name = call.get("function", {}).get("name")
                if name:
                    called_tools.append(name)
        if not called_tools:
            return False
        write_tools = {"write_file", "write_local_file", "str_replace", "apply_patch"}
        has_mkdir_without_write = "create_directory" in called_tools and not any(
            t in write_tools for t in called_tools
        )
        promise_pattern = re.compile(
            r"(?:现在|接下来|下面|马上|正在|继续|准备|开始|再).{0,12}(?:写入|写|创建|生成|编写|实现|完成|执行|补全|保存|确认|查询|搜索|抓取)"
        )
        if has_mkdir_without_write and promise_pattern.search(text):
            return True
        if len(text) <= 100 and (text.endswith((":", "：", "…", "...")) or promise_pattern.search(text)):
            return True
        return False

    @classmethod
    def consecutive_error_warning(cls, state, threshold=3):
        """Circuit-break once per tool when the same tool fails consecutively across recent calls."""
        calls_by_id = {}
        outcomes = []
        for message in state.get("messages", []):
            for call in message.get("tool_calls", []):
                name = call.get("function", {}).get("name")
                if call.get("id") and name:
                    calls_by_id[call["id"]] = name
            if message.get("role") == "tool" and message.get("tool_call_id") in calls_by_id:
                name = calls_by_id[message["tool_call_id"]]
                is_err = False
                try:
                    payload = json.loads(message.get("content", ""))
                    is_err = isinstance(payload, dict) and bool(payload.get("error"))
                except (ValueError, TypeError):
                    pass
                outcomes.append((name, is_err))
        if len(outcomes) < threshold:
            return None
        last_tool, last_err = outcomes[-1]
        if not last_err:
            return None
        streak = 0
        for name, is_err in reversed(outcomes):
            if name == last_tool and is_err:
                streak += 1
            else:
                break
        if streak < threshold:
            return None
        warned = set(state.get("tool_error_warned", []))
        if last_tool in warned:
            return None
        state["tool_error_warned"] = [*state.get("tool_error_warned", []), last_tool]
        return last_tool, streak

    @classmethod
    def extract_required_deliverables(cls, instruction: str) -> list[str]:
        """Extract explicit output file paths requested by delivery verbs in an instruction."""
        if not instruction:
            return []
        exts = r"(?:txt|md|csv|json|py|html|yaml|yml|xml|tsv|log)"
        patterns = [
            rf"(?:write|save|output|store|export|create|generate|put)\b[^\n]{{0,80}}?\b(?:to|into|as|in|file)\s+[`'\"]?([A-Za-z0-9_.\-/\\]+\.{exts})[`'\"]?",
            rf"(?:写入|保存|输出|生成|导出|落盘|写到|存为)[^\n]{{0,40}}?[`'\"]?([A-Za-z0-9_.\-/\\]+\.{exts})[`'\"]?",
        ]
        found = []
        seen = set()
        for pat in patterns:
            for match in re.finditer(pat, instruction, flags=re.IGNORECASE):
                raw = match.group(1).strip().strip("`'\"").replace("\\", "/")
                if raw.startswith("http") or raw.startswith("/"):
                    continue
                if raw not in seen:
                    seen.add(raw)
                    found.append(raw)
        return found

    @classmethod
    def missing_deliverables(cls, instruction: str, workspace_root) -> list[str]:
        """Return requested deliverable relative paths that are missing or empty in workspace_root."""
        if not workspace_root:
            return []
        root = Path(workspace_root)
        if not root.exists():
            return []
        missing = []
        for rel in cls.extract_required_deliverables(instruction):
            target = (root / rel).resolve()
            try:
                target.relative_to(root.resolve())
            except ValueError:
                continue
            if not target.is_file() or target.stat().st_size == 0:
                missing.append(rel)
        return missing
