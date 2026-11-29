import copy
import json
from dataclasses import dataclass

from app.tools.gateway import ApprovalRequired
from app.llm.protocol import ProtocolStreamFilter, ToolProtocolError, normalize_response
from app.runtime.loops import LoopGuard


@dataclass
class RunResult:
    status: str
    content: str
    snapshot: dict
    tool_name: str | None = None
    tool_args: dict | None = None


class AgentRunner:
    def __init__(self, client, gateway, max_steps=24):
        self.client, self.gateway, self.max_steps = client, gateway, max_steps

    async def run_stream(self, agent, instruction, context_messages=None, context=None):
        state = {
            "messages": [{"role": "system", "content": agent.system_prompt}]
            + copy.deepcopy(context_messages or [])
            + [{"role": "user", "content": instruction}],
            "step": 0,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            "pending": [],
        }
        async for event in self.resume(agent, state, context):
            yield event

    async def resume(self, agent, snapshot, context=None):
        state = copy.deepcopy(snapshot)
        context = {**(context or {}), "agent": agent}
        checkpoint = context.get("checkpoint")
        while state["pending"] or state["step"] < self.max_steps:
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
                self.accept_result(state, result)
                if checkpoint:
                    await checkpoint(copy.deepcopy(state))
                yield {"type": "tool_result", "name": name, "result": result}
                continue
            if LoopGuard.warning(state):
                state["messages"].append(
                    {
                        "role": "user",
                        "content": "检测到相同工具和参数已多次返回相同结果。不要继续重复调用；请使用现有结果完成回答，或改用不同策略。若无法继续，请明确说明原因。",
                    }
                )
                yield {"type": "loop_warning", "content": "重复调用已达到预警阈值，已提醒模型调整策略。"}
            state["step"] += 1
            response = None
            output_filter = ProtocolStreamFilter()
            async for chunk in self.client.stream(agent, state["messages"], self.gateway.schemas(agent)):
                if chunk.delta:
                    safe = output_filter.feed(chunk.delta)
                    if safe:
                        yield {"type": "delta", "content": safe}
                if chunk.response:
                    response = chunk.response
            if response is None:
                raise RuntimeError("模型未返回完整响应")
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
            state["messages"].append(message)
            state["pending"] = message.get("tool_calls", []).copy()
            if checkpoint:
                await checkpoint(copy.deepcopy(state))
            if not response.tool_calls:
                yield {"type": "result", "result": RunResult("done", response.content, state)}
                return
        yield {
            "type": "result",
            "result": RunResult("failed", "达到最大执行步数，请缩小任务范围后重试。", state),
        }

    @staticmethod
    def accept_result(state, result):
        call = state["pending"].pop(0)
        state["messages"].append(
            {
                "role": "tool",
                "tool_call_id": call["id"],
                "content": json.dumps(result, ensure_ascii=False, default=str),
            }
        )
