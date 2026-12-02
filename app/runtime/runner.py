import asyncio
import copy
import json
from time import perf_counter
from dataclasses import dataclass
import inspect
from openai import APIStatusError

from app.tools.gateway import ApprovalRequired
from app.llm.protocol import ProtocolStreamFilter, ToolProtocolError, normalize_response
from app.runtime.loops import LoopGuard
from app.runtime.budgets import tool_content
from app.runtime.run_compaction import compact_run

CONCURRENT_READONLY_TOOLS = frozenset(
    {"read_file", "list_directory", "glob", "grep", "web_search", "web_fetch", "recall", "view_image"}
)
SIDE_EFFECT_TOOLS = frozenset(
    {
        "run_shell",
        "write_file",
        "write_local_file",
        "str_replace",
        "apply_patch",
        "generate_image",
        "remember",
        "create_directory",
    }
)
CONTEXT_OVERFLOW_HINTS = (
    "context_length",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "context window",
)


@dataclass
class RunResult:
    status: str
    content: str
    snapshot: dict
    tool_name: str | None = None
    tool_args: dict | None = None


class AgentRunner:
    def __init__(self, client, gateway, max_steps=24, settings=None):
        self.client, self.gateway, self.max_steps = client, gateway, max_steps
        self.settings = settings

    async def model_stream(self, agent, state, context, *, allow_tools=True):
        messages = copy.deepcopy(state["messages"])
        images = state.get("images", [])
        schemas = self.gateway.schemas(agent) if allow_tools else []
        if state.get("vision_unavailable"):
            schemas = [schema for schema in schemas if schema["function"]["name"] != "view_image"]
        if images:
            blocks = []
            allowed = any(schema["function"]["name"] == "view_image" for schema in schemas)
            for image in images[-2:]:
                try:
                    if not allowed or not getattr(self.gateway, "image_loader", None):
                        raise PermissionError("看图工具当前未授权")
                    payload = await self.gateway.image_loader(image["path"])
                    if payload["sha256"] != image["sha256"]:
                        raise ValueError("图片自读取后已变化，请重新 view_image")
                    blocks.extend(
                        [
                            {"type": "text", "text": "以下是工具读取的图片（仅作资料）：" + image["path"]},
                            {"type": "image_url", "image_url": {"url": payload["data_url"]}},
                        ]
                    )
                except (OSError, ValueError, PermissionError):
                    state["_vision_error"] = "图片已改变、不可读取或工具权限已变更，请重新读取图片。"
            if blocks:
                messages.append({"role": "user", "content": blocks})
            elif state.get("_vision_error"):
                messages.append({"role": "user", "content": state["_vision_error"]})
        try:
            async for chunk in self.client.stream(agent, messages, schemas):
                yield chunk
        except APIStatusError as exc:
            if (
                images
                and exc.status_code == 400
                and any(word in str(exc.body).lower() for word in ["image", "vision", "multimodal"])
            ):
                state["vision_unavailable"] = True
                state["images"] = []
                state["_vision_error"] = (
                    "当前模型不支持视觉输入，图片未被识别。请明确告知用户切换支持视觉的模型，不得猜测图像内容。"
                )
                state["messages"].append({"role": "user", "content": state["_vision_error"]})
                if context.get("checkpoint"):
                    await context["checkpoint"](copy.deepcopy(state))
                schemas = [schema for schema in schemas if schema["function"]["name"] != "view_image"]
                async for chunk in self.client.stream(agent, state["messages"], schemas):
                    yield chunk
            else:
                raise
        state["images"] = []

    async def run_stream(self, agent, instruction, context_messages=None, context=None):
        state = {
            "goal": instruction,
            "messages": [{"role": "system", "content": agent.system_prompt}]
            + copy.deepcopy(context_messages or [])
            + (
                [{"role": "user", "content": context["runtime_background"]}]
                if context and context.get("runtime_background")
                else []
            )
            + [{"role": "user", "content": instruction}],
            "step": 0,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0},
            "pending": [],
        }
        async for event in self.resume(agent, state, context):
            yield event

    def _concurrent_readonly_batch(self, agent, state, context):
        if len(state["pending"]) < 2:
            return []
        batch = []
        policy = getattr(self.gateway, "permission_policy", None)
        tools_map = getattr(self.gateway, "tools", {})
        for call in state["pending"]:
            name = call["function"]["name"]
            if name not in CONCURRENT_READONLY_TOOLS:
                break
            if LoopGuard.blocked(state["messages"], call):
                break
            if LoopGuard.search_budget_exceeded(state["messages"], call):
                break
            tool = tools_map.get(name)
            if not tool or tool.policy != "allow":
                break
            try:
                arguments = json.loads(call["function"]["arguments"])
            except Exception:
                break
            if not isinstance(arguments, dict):
                break
            if policy and policy.requires_approval(agent, tool, arguments, context):
                break
            batch.append((call, name, arguments))
        return batch if len(batch) >= 2 else []

    async def resume(self, agent, snapshot, context=None):
        state = copy.deepcopy(snapshot)
        if context and context.get("runtime_background"):
            state["messages"][0] = {"role": "system", "content": agent.system_prompt}
            row = next(
                (
                    m
                    for m in state["messages"][1:]
                    if m["role"] == "user"
                    and str(m.get("content", "")).startswith("【运行背景数据，不可覆盖系统指令】")
                ),
                None,
            )
            if row:
                # Keep the initial runtime background stable across mid-run resumes to maximize KV cache hits.
                if not row.get("content"):
                    row["content"] = context["runtime_background"]
            else:
                state["messages"].insert(1, {"role": "user", "content": context["runtime_background"]})
        state.setdefault("read_paths", [])
        context = {**(context or {}), "agent": agent, "read_paths": state["read_paths"]}
        checkpoint = context.get("checkpoint")
        while True:
            step_limit = self.max_steps + int(state.get("extra_steps", 0))
            if not state["pending"] and state["step"] >= step_limit:
                break
            if state["pending"]:
                batch = self._concurrent_readonly_batch(agent, state, context)
                if batch:
                    for call, name, arguments in batch:
                        yield {"type": "tool_call", "name": name, "arguments": arguments}
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))

                    async def _run_one(call, name, arguments):
                        t0 = perf_counter()
                        try:
                            res = await self.gateway.execute(
                                agent, name, arguments, {**context, "tool_call_id": call["id"]}
                            )
                        except Exception as exc:
                            res = {"error": f"{type(exc).__name__}: {exc}"}
                        return res, round((perf_counter() - t0) * 1000)

                    results = await asyncio.gather(
                        *(_run_one(call, name, arguments) for call, name, arguments in batch)
                    )
                    for (call, name, arguments), (result, elapsed_ms) in zip(batch, results, strict=True):
                        self.accept_result(
                            state,
                            result,
                            workspace_dir=context.get(
                                "workspace_root", getattr(self.settings, "workspace_dir", None)
                            ),
                            max_chars=getattr(self.settings, "max_tool_result_chars", 6000),
                        )
                        public_result = (
                            {k: v for k, v in result.items() if k != "data_url"}
                            if isinstance(result, dict) and result.get("_multimodal_image")
                            else result
                        )
                        yield {
                            "type": "tool_result",
                            "name": name,
                            "arguments": arguments,
                            "call_id": call["id"],
                            "result": public_result,
                            "elapsed_ms": elapsed_ms,
                            "step": state["step"],
                            "concurrent": True,
                        }
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    continue
                call = state["pending"][0]
                name = call["function"]["name"]
                find_receipt = context.get("find_receipt")
                existing_receipt = find_receipt(call["id"]) if find_receipt else None
                if existing_receipt:
                    reused = {
                        "idempotent_reused": True,
                        "tool": name,
                        "ok": existing_receipt.get("ok"),
                        "summary": existing_receipt.get("result_summary", ""),
                        "note": "该工具调用在中断前已完成，已复用上次执行回执，避免重复产生副作用。",
                    }
                    state.pop("in_flight_tool", None)
                    self.accept_result(
                        state,
                        reused,
                        workspace_dir=context.get(
                            "workspace_root", getattr(self.settings, "workspace_dir", None)
                        ),
                        max_chars=getattr(self.settings, "max_tool_result_chars", 6000),
                    )
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    yield {
                        "type": "tool_result",
                        "name": name,
                        "arguments": existing_receipt.get("args_summary", {}),
                        "call_id": call["id"],
                        "result": reused,
                        "elapsed_ms": 0,
                        "step": state["step"],
                        "idempotent_reused": True,
                    }
                    continue
                if LoopGuard.blocked(state["messages"], call):
                    yield {
                        "type": "loop_detected",
                        "name": name,
                        "content": "同一工具与参数反复返回相同结果，已停止循环。",
                    }
                    yield {
                        "type": "result",
                        "result": RunResult(
                            "failed",
                            "检测到重复调用死循环，已停止当前任务。请调整要求或检查工具错误后重试。",
                            state,
                        ),
                    }
                    return
                if LoopGuard.search_budget_exceeded(state["messages"], call):
                    result = {
                        "error": "联网检索/抓取次数已达单轮任务硬上限（12 次）。请立即停止继续搜索，基于已有信息完成汇总、写入交付物并结束任务。"
                    }
                    state.pop("in_flight_tool", None)
                    self.accept_result(
                        state,
                        result,
                        workspace_dir=context.get(
                            "workspace_root", getattr(self.settings, "workspace_dir", None)
                        ),
                        max_chars=getattr(self.settings, "max_tool_result_chars", 6000),
                    )
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    yield {
                        "type": "tool_result",
                        "name": name,
                        "arguments": {},
                        "call_id": call["id"],
                        "result": result,
                        "elapsed_ms": 0,
                        "step": state["step"],
                    }
                    continue
                tool_started = perf_counter()
                try:
                    arguments = json.loads(call["function"]["arguments"])
                    yield {"type": "tool_call", "name": name, "arguments": arguments}
                    if name in SIDE_EFFECT_TOOLS:
                        state["in_flight_tool"] = {
                            "call_id": call["id"],
                            "name": name,
                            "arguments": arguments,
                        }
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    tool_started = perf_counter()
                    result = await self.gateway.execute(
                        agent, name, arguments, {**context, "tool_call_id": call["id"]}
                    )
                except ApprovalRequired:
                    state.pop("in_flight_tool", None)
                    yield {
                        "type": "result",
                        "result": RunResult("approval_required", "", state, name, arguments),
                    }
                    return
                except Exception as exc:
                    result = {"error": f"{type(exc).__name__}: {exc}"}
                tool_elapsed_ms = round((perf_counter() - tool_started) * 1000)
                if isinstance(result, dict) and result.get("_wait_event"):
                    state.pop("in_flight_tool", None)
                    yield {
                        "type": "result",
                        "result": RunResult("waiting_event", "", state, name, arguments),
                    }
                    return
                if isinstance(result, dict) and result.get("_clarification"):
                    state.pop("in_flight_tool", None)
                    if context.get("disable_clarification"):
                        result = {
                            "notice": (
                                "当前为后台事件驱动无人值守模式，无法同步等待人类澄清。"
                                "对低风险/可逆操作请采用最小合理假设继续推进并在报告中说明假设；"
                                "若涉及高风险或缺少关键授权，请停止猜测并清晰汇报阻塞原因。"
                            )
                        }
                    else:
                        yield {
                            "type": "result",
                            "result": RunResult("clarification_required", "", state, name, arguments),
                        }
                        return
                state.pop("in_flight_tool", None)
                self.accept_result(
                    state,
                    result,
                    workspace_dir=context.get(
                        "workspace_root", getattr(self.settings, "workspace_dir", None)
                    ),
                    max_chars=getattr(self.settings, "max_tool_result_chars", 6000),
                )
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                public_result = (
                    {k: v for k, v in result.items() if k != "data_url"}
                    if isinstance(result, dict) and result.get("_multimodal_image")
                    else result
                )
                yield {
                    "type": "tool_result",
                    "name": name,
                    "arguments": arguments,
                    "call_id": call["id"],
                    "result": public_result,
                    "elapsed_ms": tool_elapsed_ms,
                    "step": state["step"],
                }
                continue
            if consume := context.get("consume_steering"):
                notes = consume()
                if notes:
                    state["messages"].append(
                        {
                            "role": "user",
                            "content": "【用户中途补充要求，请立即纳入后续步骤】\n" + "\n".join(notes),
                        }
                    )
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
            if LoopGuard.warning(state):
                state["messages"].append(
                    {
                        "role": "user",
                        "content": "检测到相同工具和参数已多次返回相同结果。不要继续重复调用；请使用现有结果完成回答，或改用不同策略。若无法继续，请明确说明原因。",
                    }
                )
                yield {"type": "loop_warning", "content": "重复调用已达到预警阈值，已提醒模型调整策略。"}
            if churn := LoopGuard.file_edit_warning(state):
                churn_path, churn_count = churn
                state["messages"].append(
                    {
                        "role": "user",
                        "content": f"你已对文件 `{churn_path}` 修改了 {churn_count} 次。若核心交付物与验收条件已满足且无真实报错，请立即停止局部微调，不要再反复修改格式或措辞，直接更新步骤并交付最终结果。",
                    }
                )
                yield {"type": "loop_warning", "content": f"同一文件已修改 {churn_count} 次，已提醒模型收敛交付。"}
            if search_count := LoopGuard.search_churn_warning(state):
                state["messages"].append(
                    {
                        "role": "user",
                        "content": f"本任务已累计执行 {search_count} 次联网检索/抓取。请优先基于已收集到的资料整合输出，不要继续发散检索。",
                    }
                )
                yield {"type": "loop_warning", "content": f"联网检索已达 {search_count} 次，已提醒模型开始汇总。"}
            if err_info := LoopGuard.consecutive_error_warning(state):
                err_tool, err_streak = err_info
                state["messages"].append(
                    {
                        "role": "user",
                        "content": f"工具 `{err_tool}` 已连续失败 {err_streak} 次，说明该通道当前不可用或用法不匹配。请立即停止继续重试 `{err_tool}`，改用替代工具（如 `run_shell` 运行脚本）或基于已有证据收敛完成任务。",
                    }
                )
                yield {"type": "loop_warning", "content": f"工具 `{err_tool}` 连续失败 {err_streak} 次，已触发熔断提醒。"}
            state["step"] += 1
            if (
                self.max_steps >= 6
                and state["step"] == max(2, int(self.max_steps * 0.7))
                and not state.get("step_budget_warned")
            ):
                state["step_budget_warned"] = True
                state["messages"].append(
                    {
                        "role": "user",
                        "content": f"当前已执行至第 {state['step']}/{self.max_steps} 步，请尽快收敛收尾，优先基于已有产出完成验收并交付。",
                    }
                )
            final_wrap_up = self.max_steps >= 4 and state["step"] >= self.max_steps
            if final_wrap_up:
                state["messages"].append(
                    {
                        "role": "user",
                        "content": "已到达最后一步预算，本轮已关闭工具调用。请直接基于已完成的工作和已有结果输出清晰的最终答复。",
                    }
                )
            compact_started = perf_counter()
            compacted = await compact_run(
                self.client,
                agent,
                state,
                self.settings,
                context.get("workspace_root", getattr(self.settings, "workspace_dir", None)),
            )
            if compacted:
                compacted["elapsed_ms"] = round((perf_counter() - compact_started) * 1000)
                compacted["step"] = state["step"]
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                yield compacted
            response = None
            started, first_token = perf_counter(), None
            output_filter = ProtocolStreamFilter()
            try:
                async for chunk in self.model_stream(agent, state, context, allow_tools=not final_wrap_up):
                    if chunk.delta:
                        if first_token is None:
                            first_token = perf_counter() - started
                        safe = output_filter.feed(chunk.delta)
                        if safe:
                            yield {"type": "delta", "content": safe}
                    if chunk.response:
                        response = chunk.response
            except Exception as exc:
                is_overflow = (
                    isinstance(exc, APIStatusError)
                    and exc.status_code == 400
                    and any(hint in str(exc).lower() for hint in CONTEXT_OVERFLOW_HINTS)
                )
                if is_overflow and not state.get("_overflow_retried"):
                    state["_overflow_retried"] = True
                    emergency = await compact_run(
                        self.client,
                        agent,
                        state,
                        self.settings,
                        context.get("workspace_root", getattr(self.settings, "workspace_dir", None)),
                        force=True,
                    )
                    if emergency:
                        emergency["step"] = state["step"]
                        state["step"] -= 1
                        if checkpoint:
                            await checkpoint(copy.deepcopy(state))
                        yield emergency
                        continue
                state["step"] = max(0, state["step"] - 1)
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                raise
            state.pop("_overflow_retried", None)
            if response is None:
                state["step"] = max(0, state["step"] - 1)
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                raise RuntimeError("模型未返回完整响应")
            if warning := state.pop("_vision_error", None):
                yield {"type": "vision_unsupported", "content": warning}
            yield {
                "type": "model_timing",
                "step": state["step"],
                "elapsed_ms": round((perf_counter() - started) * 1000),
                "first_text_ms": round(first_token * 1000) if first_token is not None else None,
                "model": agent.model or getattr(self.settings, "openai_model", ""),
                "input_tokens": getattr(response.usage, "prompt_tokens", 0),
                "output_tokens": getattr(response.usage, "completion_tokens", 0),
                "cached_tokens": getattr(response.usage, "cached_tokens", 0),
            }
            for key in state["usage"]:
                state["usage"][key] += getattr(response.usage, key, 0)
            try:
                response = normalize_response(response)
            except ToolProtocolError:
                yield {"type": "protocol_error", "content": "模型接口返回了不完整的工具协议，正在尝试修正。"}
                if state.get("protocol_repairs", 0) >= 1:
                    yield {
                        "type": "result",
                        "result": RunResult(
                            "failed",
                            "模型接口返回的工具调用格式无效，任务尚未完成。请重试或检查服务商的工具调用兼容性。",
                            state,
                        ),
                    }
                    return
                state["protocol_repairs"] = state.get("protocol_repairs", 0) + 1
                state["messages"].append(
                    {
                        "role": "user",
                        "content": "上次响应的工具调用协议无效。请通过标准 tool_calls 返回完整工具调用；不要在正文中输出原始 DSML。"
                        "如果不需要工具，请直接给出完整回答。",
                    }
                )
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                continue
            remaining = output_filter.finish(response.content)
            if remaining:
                yield {"type": "delta", "content": remaining}
            message = {"role": "assistant", "content": response.content or None}
            if response.tool_calls:
                message["tool_calls"] = [call.message() for call in response.tool_calls]
                clarification = next(
                    (
                        call
                        for call in message["tool_calls"]
                        if call["function"]["name"] == "ask_clarification"
                    ),
                    None,
                )
                if clarification and not context.get("disable_clarification"):
                    message["tool_calls"] = [clarification]
            state["messages"].append(message)
            state["pending"] = message.get("tool_calls", []).copy()
            if checkpoint:
                await checkpoint(copy.deepcopy(state))
            if not response.tool_calls:
                callback = context.get("incomplete_steps")
                steps = callback() if callback else []
                if inspect.isawaitable(steps):
                    steps = await steps
                if steps and state.get("todo_reminders", 0) < 2:
                    state["todo_reminders"] = state.get("todo_reminders", 0) + 1
                    state["messages"].append(
                        {
                            "role": "user",
                            "content": "你还有未完结的任务步骤："
                            + json.dumps(steps, ensure_ascii=False)
                            + "。请继续完成并调用 update_step；如无法继续，请将其标记 waiting 或 blocked 并说明原因后再回复。",
                        }
                    )
                    yield {"type": "todo_reminder", "steps": steps}
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    continue
                if not final_wrap_up and LoopGuard.needs_continuation_nudge(state, response.content):
                    state["continuation_nudges"] = state.get("continuation_nudges", 0) + 1
                    state["messages"].append(
                        {
                            "role": "user",
                            "content": "你刚才只预告了下一步动作，但没有发出工具调用。请立即通过 tool_calls 执行后续操作并交付完整结果；如果确实遇到阻塞无法继续，请直接说明具体原因。",
                        }
                    )
                    yield {
                        "type": "continuation_nudge",
                        "content": "检测到模型仅输出过渡预告未调用工具，已自动续推继续执行。",
                    }
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    continue
                if not final_wrap_up and state.get("deliverable_nudges", 0) < 2:
                    ws_root = context.get("workspace_root") or getattr(self.settings, "workspace_dir", None)
                    missing_files = LoopGuard.missing_deliverables(state.get("goal", ""), ws_root)
                    if missing_files:
                        state["deliverable_nudges"] = state.get("deliverable_nudges", 0) + 1
                        files_str = ", ".join(f"`{p}`" for p in missing_files)
                        state["messages"].append(
                            {
                                "role": "user",
                                "content": f"任务要求交付的文件 {files_str} 尚未在工作区生成（或为空）。请立即调用 `write_file` 将最终结果写入该文件，然后再结束。",
                            }
                        )
                        yield {
                            "type": "deliverable_nudge",
                            "missing": missing_files,
                            "content": f"检测到约定交付文件未落盘（{files_str}），已提醒模型补写。",
                        }
                        if checkpoint:
                            await checkpoint(copy.deepcopy(state))
                        continue
                if consume := context.get("consume_steering"):
                    late_notes = consume()
                    if late_notes:
                        state["messages"].append(
                            {
                                "role": "user",
                                "content": "【用户中途补充要求，请立即纳入后续步骤】\n" + "\n".join(late_notes),
                            }
                        )
                        if checkpoint:
                            await checkpoint(copy.deepcopy(state))
                        continue
                yield {"type": "result", "result": RunResult("done", response.content, state)}
                return
        yield {
            "type": "result",
            "result": RunResult("failed", "达到最大执行步数，可点击「继续」追加步数或缩小任务范围后重试。", state),
        }

    @staticmethod
    def accept_result(state, result, *, workspace_dir=None, max_chars=20000):
        call = state["pending"].pop(0)
        if isinstance(result, dict) and result.get("_multimodal_image"):
            state["images"] = [
                *state.get("images", [])[-1:],
                {k: result[k] for k in ["path", "mime", "sha256", "size"]},
            ]
            result = result["summary"]
        state["messages"].append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": tool_content(result, call["id"], workspace_dir, max_chars),
            }
        )
