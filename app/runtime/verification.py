"""Deterministic workspace acceptance checks. Natural-language claims never auto-pass."""

import json
import re
from pathlib import Path


def receipt(name, arguments, result, call_id=None):
    args = {
        key: value
        for key, value in (arguments if isinstance(arguments, dict) else {}).items()
        if key not in {"content", "old_str", "new_str", "patch"}
    }
    ok = not (
        isinstance(result, dict)
        and (
            result.get("error")
            or result.get("ok") is False
            or result.get("verified") is False
            or result.get("exit_code", 0) != 0
        )
    )
    if isinstance(result, str) and result.startswith("User denied"):
        ok = False
    record = {"tool": name, "args_summary": args, "ok": bool(ok), "call_id": call_id}
    if name == "run_shell" and isinstance(result, dict):
        record.update(exit_code=result.get("exit_code"), output_tail=str(result.get("output", ""))[-1000:])
    if name == "apply_patch" and isinstance(result, dict):
        record["files"] = [
            {key: row.get(key) for key in ("path", "action")} for row in result.get("files", [])
        ][:100]
    return record


def verify(criteria, receipts, workspace, path_validator=None):
    root = Path(workspace).resolve()

    def resolve(value):
        path = path_validator(value) if path_validator else (root / value).resolve()
        if not path.resolve().is_relative_to(root):
            raise PermissionError("验收路径超出工作区")
        return path.resolve()

    checks = []
    for criterion in criteria:
        check = {"criterion": criterion, "checked": False, "verdict": "UNVERIFIED"}
        file_rule = re.fullmatch(r"file:(.+) (exists|non-empty|json-valid)", criterion)
        written = re.fullmatch(r"file_written:(.+)", criterion)
        test_command = (
            criterion.removeprefix("tests_passed:").strip() if criterion.startswith("tests_passed:") else None
        )
        if test_command is not None:
            check["checked"] = True
            matches = [
                row
                for row in receipts
                if row.get("tool") == "run_shell"
                and row.get("args_summary", {}).get("command", "").strip() == test_command
            ]
            command_is_fake = re.match(r"^(?:echo\b|printf\b|#|rem\b|::)", test_command, re.I)
            passed = next(
                (
                    row
                    for row in reversed(matches)
                    if row.get("ok")
                    and row.get("exit_code") == 0
                    and not re.search(
                        r"\b(?:[1-9]\d*\s+failed|ERROR|BUILD FAILURE|FAILED)\b|\b0 passed\b|Ran 0 tests",
                        row.get("output_tail", ""),
                    )
                ),
                None,
            )
            check["verdict"] = "holds" if passed and not command_is_fake else "does not hold"
            if passed and not re.search(
                r"\b[1-9]\d* passed\b|\bOK\b|test result: ok|\bok \S+", passed.get("output_tail", "")
            ):
                check["detail"] = "命令真实退出码为 0，但没有识别到常见测试通过摘要，请复核输出。"
            checks.append(check)
            continue
        if file_rule or written:
            check["checked"] = True
            try:
                path = resolve((file_rule or written)[1])
                holds = path.is_file()
                if file_rule and file_rule[2] == "non-empty":
                    holds = holds and path.stat().st_size > 0
                if file_rule and file_rule[2] == "json-valid":
                    holds = holds and path.stat().st_size <= 1_000_000
                    if holds:
                        json.loads(
                            path.read_text(encoding="utf-8-sig"),
                            parse_constant=lambda value: (_ for _ in ()).throw(
                                ValueError("invalid JSON constant")
                            ),
                        )
                if written:
                    holds = holds and any(
                        row["ok"]
                        and (
                            (
                                row["tool"] in {"write_file", "str_replace", "generate_image"}
                                and resolve(row.get("args_summary", {}).get("path", "")) == path
                            )
                            or (
                                row["tool"] == "apply_patch"
                                and any(
                                    file.get("action") in {"updated", "added"}
                                    and resolve(file.get("path", "")) == path
                                    for file in row.get("files", [])
                                )
                            )
                        )
                        for row in receipts
                    )
                check["verdict"] = "holds" if holds else "does not hold"
            except (OSError, ValueError, PermissionError, RecursionError):
                check["verdict"] = "does not hold"
        checks.append(check)
    return {
        "all_hold": all(check["checked"] and check["verdict"] == "holds" for check in checks),
        "checks": checks,
    }
