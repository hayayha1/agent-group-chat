import copy
import json
from dataclasses import dataclass

from app.tools.gateway import ApprovalRequired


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
            state["step"] += 1
            response = None
            async for chunk in self.client.stream(agent, state["messages"], self.gateway.schemas(agent)):
                if chunk.delta:
                    yield {"type": "delta", "content": chunk.delta}
                if chunk.response:
                    response = chunk.response
            if response is None:
                raise RuntimeError("模型未返回完整响应")
            for key in state["usage"]:
                state["usage"][key] += getattr(response.usage, key)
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
