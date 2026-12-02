from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

from app.eval_cli import run_eval_task


def _normalize_gaia_answer(raw: str) -> str:
    no_nl = raw.replace("\r", "").replace("\n", " ")
    return " ".join(no_nl.split()).strip().lower()


async def _run_single_gaia_task(task_dir: Path, timeout: float, sem: asyncio.Semaphore) -> dict:
    async with sem:
        raw_inst = (task_dir / "instruction.md").read_text(encoding="utf-8", errors="replace")
        # Rewrite container-specific /app/answer.txt path to relative workspace path.
        instruction = raw_inst.replace("/app/answer.txt", "answer.txt")
        expected_path = task_dir / "tests" / "expected_answer.txt"
        expected_raw = expected_path.read_text(encoding="utf-8", errors="replace") if expected_path.exists() else ""

        with tempfile.TemporaryDirectory(prefix=f"gaia_{task_dir.name[:8]}_", ignore_cleanup_errors=True) as tmp:
            ws = Path(tmp) / "workspace"
            ws.mkdir(parents=True, exist_ok=True)
            src_ws = task_dir / "environment" / "workspace"
            if src_ws.exists() and src_ws.is_dir():
                shutil.copytree(src_ws, ws, dirs_exist_ok=True)

            instruction_with_hint = (
                f"{instruction}\n\n"
                f"Workspace path: {ws}\n"
                "Write ONLY the final answer string to `answer.txt` inside the workspace."
            )

            report = await run_eval_task(
                instruction_with_hint,
                ws,
                max_steps=30,
                timeout=timeout,
                web_search=True,
            )

            ans_file = ws / "answer.txt"
            agent_raw = ans_file.read_text(encoding="utf-8", errors="replace") if ans_file.exists() else ""
            norm_expected = _normalize_gaia_answer(expected_raw)
            passed = bool(
                ans_file.exists()
                and expected_raw
                and _normalize_gaia_answer(agent_raw) == norm_expected
            )
            result_text = str(report.get("result") or "")
            norm_result_text = _normalize_gaia_answer(result_text)

            return {
                "task_id": task_dir.name,
                "passed": passed,
                "status": report["status"],
                "duration_ms": report["duration_ms"],
                "agent_answer": _normalize_gaia_answer(agent_raw) if ans_file.exists() else None,
                "expected_answer": norm_expected,
                "expected_in_result_text": bool(norm_expected and norm_expected in norm_result_text),
                "raw_result_excerpt": result_text[-600:] if result_text else None,
                "usage": report["usage"],
                "trace": {
                    "llm_calls": report["trace"]["llm_calls"],
                    "tool_calls": report["trace"]["tool_calls"],
                    "tools_executed": report["trace"]["tools_executed"],
                },
            }


async def run_gaia_suite(
    dataset_dir: Path,
    limit: int = 10,
    concurrency: int = 2,
    timeout: float = 300.0,
    task_ids: list[str] | None = None,
) -> dict:
    all_dirs = sorted(p for p in dataset_dir.iterdir() if p.is_dir())
    if task_ids:
        wanted = set(task_ids)
        task_dirs = [p for p in all_dirs if p.name in wanted][:limit]
    else:
        task_dirs = all_dirs[:limit]
    sem = asyncio.Semaphore(concurrency)
    results = await asyncio.gather(*[_run_single_gaia_task(t, timeout, sem) for t in task_dirs])

    passed = sum(1 for r in results if r["passed"])
    total_in = sum(r["usage"]["prompt_tokens"] for r in results)
    total_cached = sum(r["usage"]["cached_tokens"] for r in results)
    total_out = sum(r["usage"]["completion_tokens"] for r in results)

    return {
        "dataset": str(dataset_dir),
        "total": len(results),
        "passed": passed,
        "pass_rate": round(passed / len(results), 4) if results else 0.0,
        "usage": {
            "prompt_tokens": total_in,
            "cached_tokens": total_cached,
            "completion_tokens": total_out,
            "cache_hit_rate": round(total_cached / total_in, 4) if total_in else 0.0,
        },
        "cases": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run local Harbor GAIA benchmark tasks.")
    parser.add_argument("--dataset-dir", default="evals/datasets/gaia", help="Downloaded GAIA dataset path.")
    parser.add_argument("-l", "--limit", type=int, default=10, help="Number of tasks to run.")
    parser.add_argument("-n", "--concurrency", type=int, default=2, help="Concurrent tasks.")
    parser.add_argument("--timeout", type=float, default=300.0, help="Per-task timeout in seconds.")
    parser.add_argument("--task-ids", nargs="*", default=None, help="Explicit GAIA task IDs to run.")
    parser.add_argument(
        "--output",
        default="evals/gaia_results/latest_10.json",
        help="Output JSON report path.",
    )
    args = parser.parse_args(argv)

    summary = asyncio.run(
        run_gaia_suite(
            Path(args.dataset_dir),
            limit=args.limit,
            concurrency=args.concurrency,
            timeout=args.timeout,
            task_ids=args.task_ids,
        )
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
