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

    async def model_stream(self, agent, state, context):
        messages = copy.deepcopy(state["messages"])
        images = state.get("images", [])
        schemas = self.gateway.schemas(agent)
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
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            "pending": [],
        }
        async for event in self.resume(agent, state, context):
            yield event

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
                row["content"] = context["runtime_background"]
            else:
                state["messages"].insert(1, {"role": "user", "content": context["runtime_background"]})
        state.setdefault("read_paths", [])
        context = {**(context or {}), "agent": agent, "read_paths": state["read_paths"]}
        checkpoint = context.get("checkpoint")
        while True:
            if not state["pending"] and state["step"] >= self.max_steps:
                break
            if state["pending"]:
                call = state["pending"][0]
                name = call["function"]["name"]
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
                try:
                    arguments = json.loads(call["function"]["arguments"])
                    yield {"type": "tool_call", "name": name, "arguments": arguments}
                    if checkpoint:
                        await checkpoint(copy.deepcopy(state))
                    result = await self.gateway.execute(
                        agent, name, arguments, {**context, "tool_call_id": call["id"]}
                    )
                except ApprovalRequired:
                    yield {
                        "type": "result",
                        "result": RunResult("approval_required", "", state, name, arguments),
                    }
                    return
                except Exception as exc:
                    result = {"error": f"{type(exc).__name__}: {exc}"}
                if isinstance(result, dict) and result.get("_clarification"):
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
                self.accept_result(
                    state,
                    result,
                    workspace_dir=context.get(
                        "workspace_root", getattr(self.settings, "workspace_dir", None)
                    ),
                    max_chars=getattr(self.settings, "max_tool_result_chars", 20000),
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
            state["step"] += 1
            compacted = await compact_run(
                self.client,
                agent,
                state,
                self.settings,
                context.get("workspace_root", getattr(self.settings, "workspace_dir", None)),
            )
            if compacted:
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                yield compacted
            response = None
            started, first_token = perf_counter(), None
            output_filter = ProtocolStreamFilter()
            async for chunk in self.model_stream(agent, state, context):
                if chunk.delta:
                    if first_token is None:
                        first_token = perf_counter() - started
                    safe = output_filter.feed(chunk.delta)
                    if safe:
                        yield {"type": "delta", "content": safe}
                if chunk.response:
                    response = chunk.response
            if response is None:
                raise RuntimeError("模型未返回完整响应")
            if warning := state.pop("_vision_error", None):
                yield {"type": "vision_unsupported", "content": warning}
            yield {
                "type": "model_timing",
                "step": state["step"],
                "elapsed_ms": round((perf_counter() - started) * 1000),
                "first_text_ms": round(first_token * 1000) if first_token is not None else None,
            }
            for key in state["usage"]:
                state["usage"][key] += getattr(response.usage, key)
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
                yield {"type": "result", "result": RunResult("done", response.content, state)}
                return
        yield {
            "type": "result",
            "result": RunResult("failed", "达到最大执行步数，请缩小任务范围后重试。", state),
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
