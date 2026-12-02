from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from app.eval_cli import MockEvalClient, run_eval_task
from app.llm.types import LLMResponse, StreamChunk, TokenUsage, ToolCall


class _ScriptedHarnessClient(MockEvalClient):
    """Deterministic multi-step LLM client for offline local harness benchmarking."""

    def __init__(self, steps: list[tuple[str, dict] | str]):
        super().__init__()
        self.steps = steps
        self.idx = 0

    async def stream(self, agent, messages, tools=None):
        step = self.steps[min(self.idx, len(self.steps) - 1)]
        self.idx += 1
        prompt_tokens = 180 + self.idx * 40
        cached_tokens = 90 + self.idx * 30
        if isinstance(step, tuple):
            name, arguments = step
            call = ToolCall(
                id=f"call_harness_{self.idx}",
                name=name,
                arguments=json.dumps(arguments, ensure_ascii=False),
            )
            yield StreamChunk(
                response=LLMResponse(
                    content="",
                    tool_calls=[call],
                    usage=TokenUsage(
                        prompt_tokens=prompt_tokens,
                        completion_tokens=28,
                        cached_tokens=cached_tokens,
                    ),
                )
            )
            return
        yield StreamChunk(
            response=LLMResponse(
                content=step,
                tool_calls=[],
                usage=TokenUsage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=22,
                    cached_tokens=cached_tokens,
                ),
            )
        )


def _setup_buggy_repo(ws: Path) -> None:
    (ws / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (ws / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )


async def run_local_suite(*, live: bool = False) -> dict:
    results = []

    with tempfile.TemporaryDirectory(prefix="local_harness_") as tmp:
        root = Path(tmp)

        # Case 1: Bug fix + pytest verification in isolated workspace
        ws1 = root / "case1_bugfix"
        ws1.mkdir(parents=True, exist_ok=True)
        _setup_buggy_repo(ws1)
        client1 = (
            None
            if live
            else _ScriptedHarnessClient(
                [
                    ("read_file", {"path": "calc.py"}),
                    ("write_file", {"path": "calc.py", "content": "def add(a: int, b: int) -> int:\n    return a + b\n"}),
                    ("run_shell", {"command": f'"{sys.executable}" -m pytest -q'}),
                    "Fixed add() in calc.py and verified test_calc.py passes.",
                ]
            )
        )
        rep1 = await run_eval_task(
            "Fix the bug in calc.py so that test_calc.py passes, and verify with pytest.",
            ws1,
            max_steps=10,
            timeout=120.0,
            client_override=client1,
        )
        py_check = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"],
            cwd=ws1,
            capture_output=True,
            text=True,
            check=False,
        )
        passed1 = rep1["status"] == "done" and py_check.returncode == 0
        results.append(
            {
                "case": "bugfix_and_pytest",
                "passed": passed1,
                "status": rep1["status"],
                "duration_ms": rep1["duration_ms"],
                "usage": rep1["usage"],
                "tool_calls": rep1["trace"]["tool_calls"],
                "pytest_exit": py_check.returncode,
            }
        )

        # Case 2: Shell diagnostics & artifact creation under full_access
        ws2 = root / "case2_shell_diag"
        ws2.mkdir(parents=True, exist_ok=True)
        client2 = (
            None
            if live
            else _ScriptedHarnessClient(
                [
                    ("run_shell", {"command": f'"{sys.executable}" --version'}),
                    (
                        "write_file",
                        {"path": "env_report.txt", "content": "python_checked=true\nmode=full_access\n"},
                    ),
                    "Environment check complete and written to env_report.txt.",
                ]
            )
        )
        rep2 = await run_eval_task(
            "Run python --version via shell and write a short summary to env_report.txt.",
            ws2,
            max_steps=10,
            timeout=120.0,
            client_override=client2,
        )
        passed2 = (
            rep2["status"] == "done"
            and (ws2 / "env_report.txt").exists()
            and rep2["trace"]["tool_calls"] >= 1
        )
        results.append(
            {
                "case": "shell_diag_full_access",
                "passed": passed2,
                "status": rep2["status"],
                "duration_ms": rep2["duration_ms"],
                "usage": rep2["usage"],
                "tool_calls": rep2["trace"]["tool_calls"],
            }
        )

    passed_count = sum(1 for r in results if r["passed"])
    return {
        "mode": "live" if live else "offline_deterministic",
        "total": len(results),
        "passed": passed_count,
        "pass_rate": round(passed_count / len(results), 4) if results else 0.0,
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local harness evaluation suite.")
    parser.add_argument("--live", action="store_true", help="Use live LLM from .env instead of deterministic client.")
    args = parser.parse_args(argv)
    summary = asyncio.run(run_local_suite(live=args.live))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
