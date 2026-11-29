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
