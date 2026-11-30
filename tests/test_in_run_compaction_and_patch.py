import pytest

from app.tools.builtin import Builtins
from app.runtime.verification import receipt, verify
from app.runtime.run_compaction import compact_run
from tests.conftest import MockLLM
from app.llm.types import LLMResponse


async def test_line_pagination_and_legacy_character_offsets(settings):
    tools = Builtins(settings, None)
    tools.path("code.txt").write_text("one\ntwo\nthree\n", encoding="utf-8")
    assert (
        await tools.read_file({"path": "code.txt", "start_line": 2, "end_line": 3}, {})
    ) == "2| two\n3| three\n"
    assert (await tools.read_file({"path": "code.txt", "offset": 4, "limit": 3}, {})).startswith("two")
    assert (await tools.read_file({"path": "code.txt", "line_numbers": False}, {})) == "one\ntwo\nthree\n"


async def test_patch_validates_all_files_before_writing(settings):
    tools = Builtins(settings, None)
    context = {}
    tools.path("a.txt").write_text("old\n", encoding="utf-8")
    tools.path("delete.txt").write_text("gone\n", encoding="utf-8")
    patch = "*** Begin Patch\n*** Update File: a.txt\n@@\n-old\n+new\n*** Add File: b.txt\n+added\n*** Delete File: delete.txt\n*** End Patch"
    with pytest.raises(PermissionError):
        await tools.apply_patch({"patch": patch}, context)
    await tools.read_file({"path": "a.txt"}, context)
    await tools.read_file({"path": "delete.txt"}, context)
    with pytest.raises(ValueError):
        await tools.apply_patch({"patch": patch.replace("-old", "-mismatch")}, context)
    assert tools.path("a.txt").read_text() == "old\n" and not tools.path("b.txt").exists()
    result = await tools.apply_patch({"patch": patch}, context)
    assert len(result["files"]) == 3 and tools.path("a.txt").read_text() == "new\n"
    evidence = receipt("apply_patch", {"patch": patch}, result)
    assert "patch" not in evidence["args_summary"]
    assert verify(["file_written:a.txt"], [evidence], tools.root)["all_hold"]
    assert not tools.path("delete.txt").exists()
    with pytest.raises(PermissionError):
        await tools.apply_patch(
            {"patch": "*** Begin Patch\n*** Add File: ../escape\n+bad\n*** End Patch"}, context
        )


async def test_unified_diff_and_rollback_on_io_failure(settings, monkeypatch):
    tools = Builtins(settings, None)
    context = {}
    tools.path("a.txt").write_text("a\nb\n", encoding="utf-8")
    await tools.read_file({"path": "a.txt"}, context)
    patch = "--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+new\n"
    original = tools.atomic_text

    def write(path, content):
        if path.name == "new.txt":
            raise OSError("simulated failure")
        return original(path, content)

    monkeypatch.setattr(tools, "atomic_text", write)
    with pytest.raises(OSError):
        await tools.apply_patch({"patch": patch}, context)
    assert tools.path("a.txt").read_text() == "a\nb\n"
    monkeypatch.setattr(tools, "atomic_text", original)
    await tools.apply_patch({"patch": patch}, context)
    assert tools.path("a.txt").read_text() == "a\nc\n"


async def test_run_compaction_keeps_tool_pairs_goal_and_artifact(agent, settings):
    settings.in_run_compact_trigger_chars = 20000
    settings.in_run_keep_recent_messages = 4
    messages = [{"role": "system", "content": "static"}, {"role": "user", "content": "GOAL"}]
    for index in range(8):
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": str(index),
                            "function": {"name": "read_file", "arguments": "{}"},
                            "type": "function",
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": str(index), "content": "x" * 5000},
            ]
        )
    state = {
        "messages": messages,
        "pending": [],
        "goal": "GOAL",
        "usage": {"prompt_tokens": 0, "completion_tokens": 0},
    }
    event = await compact_run(MockLLM([LLMResponse("facts")]), agent, state, settings, settings.workspace_dir)
    assert event and event["chars_after"] < event["chars_before"]
    assert state["messages"][0]["content"] == "static" and state["messages"][1]["content"] == "GOAL"
    pending = set()
    for row in state["messages"]:
        if row.get("tool_calls"):
            pending.update(call["id"] for call in row["tool_calls"])
        if row["role"] == "tool":
            assert row["tool_call_id"] in pending
            pending.remove(row["tool_call_id"])
    assert not pending


def test_tests_passed_requires_actual_matching_command(tmp_path):
    good = receipt("run_shell", {"command": "pytest"}, {"exit_code": 0, "output": "3 passed in 1s"})
    bad = receipt("run_shell", {"command": "pytest"}, {"exit_code": 0, "output": "1 FAILED"})
    assert verify(["tests_passed:pytest"], [good], tmp_path)["all_hold"]
    assert not verify(["tests_passed:pytest"], [bad], tmp_path)["all_hold"]
    assert not verify(["tests_passed:pytest"], [], tmp_path)["all_hold"]
    echo = receipt("run_shell", {"command": "echo pytest"}, {"exit_code": 0, "output": "OK"})
    assert not verify(["tests_passed:pytest"], [echo], tmp_path)["all_hold"]
