"""Run-scoped call/result fingerprints, reconstructed from persisted checkpoints.

Following DeerFlow's guard: changed results count as progress; tool IDs and JSON key
order do not. Warnings are inserted only after all tool results, preserving pairing.
"""

import hashlib
import json
from collections import Counter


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
    def search_churn_warning(cls, state, threshold=8):
        """Warn once when a run accumulates too many web_search/web_fetch calls."""
        if state.get("search_churn_warned"):
            return 0
        count = 0
        for message in state.get("messages", []):
            for call in message.get("tool_calls", []):
                if call.get("function", {}).get("name") in {"web_search", "web_fetch"}:
                    count += 1
        if count >= threshold:
            state["search_churn_warned"] = True
            return count
        return 0
