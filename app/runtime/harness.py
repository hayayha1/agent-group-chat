"""Pluggable single-agent execution harness abstraction and registry.

Decouples multi-agent orchestration (Orchestrator) from the underlying single-agent
execution loop (AgentRunner or any external harness adapter) while preserving 100%
backward compatibility with persisted Task snapshots.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Protocol, runtime_checkable

from app.runtime.runner import AgentRunner


@runtime_checkable
class AgentHarness(Protocol):
    name: str
    description: str

    def run_stream(
        self,
        agent: Any,
        instruction: str,
        context_messages: list[dict] | None = None,
        context: dict | None = None,
    ) -> AsyncIterator[dict]: ...

    def resume(
        self,
        agent: Any,
        snapshot: dict,
        context: dict | None = None,
    ) -> AsyncIterator[dict]: ...

    def accept_result(
        self,
        state: dict,
        result: Any,
        *,
        workspace_dir: Any = None,
        max_chars: int = 20000,
    ) -> None: ...

    def has_checkpoint(self, snapshot: dict | None) -> bool: ...

    def is_already_finished(self, snapshot: dict | None, steps: list[dict]) -> tuple[bool, str]: ...


class BuiltinHarness:
    """Default harness wrapping the native AgentRunner with zero behavior change."""

    name = "builtin"
    description = "内置高速引擎（并发只读工具、断点续跑、幂等回执、DSML 兼容）"

    def __init__(self, client, gateway, max_steps=24, settings=None):
        self.runner = AgentRunner(client, gateway, max_steps=max_steps, settings=settings)

    def run_stream(self, agent, instruction, context_messages=None, context=None):
        return self.runner.run_stream(
            agent,
            instruction,
            context_messages=context_messages,
            context=context,
        )

    def resume(self, agent, snapshot, context=None):
        return self.runner.resume(agent, snapshot, context=context)

    def accept_result(self, state, result, *, workspace_dir=None, max_chars=20000):
        AgentRunner.accept_result(state, result, workspace_dir=workspace_dir, max_chars=max_chars)

    def has_checkpoint(self, snapshot):
        return bool(snapshot and "messages" in snapshot)

    def is_already_finished(self, snapshot, steps):
        if (
            snapshot
            and "messages" in snapshot
            and not snapshot.get("pending")
            and snapshot["messages"]
            and snapshot["messages"][-1].get("role") == "assistant"
            and not any(s.get("status") in {"pending", "in_progress"} for s in (steps or []))
        ):
            return True, snapshot["messages"][-1].get("content") or ""
        return False, ""


@dataclass
class HarnessSpec:
    name: str
    description: str
    factory: Callable[..., AgentHarness]


class HarnessRegistry:
    """Registry of pluggable AgentHarness implementations."""

    def __init__(self):
        self._specs: dict[str, HarnessSpec] = {}

    def register(self, name: str, factory: Callable[..., AgentHarness], *, description: str = "") -> None:
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("Harness 名称不能为空")
        self._specs[clean] = HarnessSpec(name=clean, description=description, factory=factory)

    def unregister(self, name: str) -> None:
        if name == "builtin":
            raise ValueError("内置 builtin harness 不能移除")
        self._specs.pop(name, None)

    def has(self, name: str) -> bool:
        return name in self._specs

    def names(self) -> list[str]:
        return list(self._specs.keys())

    def list_specs(self) -> list[dict]:
        return [{"name": s.name, "description": s.description} for s in self._specs.values()]

    def create(
        self,
        name: str | None,
        *,
        client: Any,
        gateway: Any,
        max_steps: int = 24,
        settings: Any = None,
    ) -> AgentHarness:
        key = (name or "builtin").strip() or "builtin"
        spec = self._specs.get(key)
        if spec is None:
            raise ValueError(f"未注册的 Harness：{key}")
        return spec.factory(client=client, gateway=gateway, max_steps=max_steps, settings=settings)


def default_harness_registry() -> HarnessRegistry:
    registry = HarnessRegistry()
    registry.register(
        BuiltinHarness.name,
        BuiltinHarness,
        description=BuiltinHarness.description,
    )
    return registry
