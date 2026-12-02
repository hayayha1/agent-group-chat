import inspect
import asyncio
from dataclasses import dataclass
from app.tools.permissions import PermissionPolicy
from app.db.models import Task, Room
from app.tools.scope import workspace_scope, bound_scope


class ApprovalRequired(Exception):
    pass


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: object
    policy: str = "allow"
    direct_result: object = None

    def schema(self):
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


class ToolGateway:
    def __init__(self):
        self.tools = {}
        self.permission_policy = PermissionPolicy()

    def register(self, tool):
        if tool.policy not in {"allow", "ask", "block"}:
            raise ValueError("工具策略必须是 allow、ask 或 block")
        self.tools[tool.name] = tool

    def unregister(self, name):
        self.tools.pop(name, None)

    @staticmethod
    def is_tool_allowed(name, allowed_tools):
        for entry in allowed_tools:
            if entry == name:
                return True
            if entry.endswith("*") and name.startswith(entry[:-1]):
                return True
        return False

    def schemas(self, agent):
        current = self.permission_policy.current_agent(agent)
        return [
            t.schema()
            for t in sorted(self.tools.values(), key=lambda tool: tool.name)
            if self.is_tool_allowed(t.name, agent.allowed_tools)
            and self.is_tool_allowed(t.name, current.allowed_tools)
            and t.policy != "block"
            and (t.name != "dispatch_subtasks" or agent.id == "manager")
        ]

    async def execute(self, agent, name, arguments, context=None, bypass_ask=False):
        tool = self.tools.get(name)
        current = self.permission_policy.current_agent(agent)
        if (
            tool
            and not current.archived
            and self.is_tool_allowed(name, current.allowed_tools)
            and not self.is_tool_allowed(name, agent.allowed_tools)
            and context
            and context.get("restricted_chat")
        ):
            raise PermissionError("本轮为明确的问候或概念问答，请直接回答；真实操作请求应重新提交")
        if (
            current.archived
            or not tool
            or not self.is_tool_allowed(name, agent.allowed_tools)
            or not self.is_tool_allowed(name, current.allowed_tools)
            or tool.policy == "block"
        ):
            raise PermissionError(f"工具不允许执行：{name}")
        if self.permission_policy.db and context and context.get("room_id"):
            room = self.permission_policy.db.get(Room, context["room_id"])
            if room and not room.web_search_enabled and name in {"web_search", "web_fetch"}:
                raise PermissionError("当前会话已关闭联网搜索")
        if self.permission_policy.db and context and context.get("task_id"):
            task = self.permission_policy.db.get(Task, context["task_id"])
            if task and task.status == "cancelled":
                raise asyncio.CancelledError()
        if name == "dispatch_subtasks" and agent.id != "manager":
            raise PermissionError("只有总管家可以派单")
        if not isinstance(arguments, dict):
            raise ValueError("工具参数必须为对象")
        self.validate(tool.parameters, arguments)
        if (
            context
            and context.get("require_plan")
            and name not in {"plan_steps", "update_step", "dispatch_subtasks"}
        ):
            await context["require_plan"]()
        if self.permission_policy.requires_approval(agent, tool, arguments, context) and not bypass_ask:
            raise ApprovalRequired(name)
        if (
            name == "run_shell"
            and current.permission_mode == "approve_for_me"
            and self.permission_policy.readonly_shell(arguments)
        ):
            context = {**(context or {}), "reviewed_readonly": True}
        root = (context or {}).get("workspace_root")
        bound = bool(root)
        if self.permission_policy.db and context and context.get("room_id"):
            room = self.permission_policy.db.get(Room, context["room_id"])
            bound = bool(room and room.workspace_path)
            root = room.workspace_path if room and room.workspace_path else root
        token = workspace_scope.set(root)
        binding = bound_scope.set(bound)
        try:
            value = tool.handler(arguments, context or {})
            return await value if inspect.isawaitable(value) else value
        finally:
            workspace_scope.reset(token)
            bound_scope.reset(binding)

    @classmethod
    def validate(cls, schema, value, path="arguments"):
        types = {
            "object": dict,
            "array": list,
            "string": str,
            "boolean": bool,
            "integer": int,
            "number": (int, float),
            "null": type(None),
        }
        expected = schema.get("type")
        if isinstance(expected, list):
            if value is None and "null" in expected:
                return
            non_null = [t for t in expected if t != "null"]
            if len(non_null) == 1:
                expected = non_null[0]
            else:
                if not any(
                    isinstance(value, types[t])
                    and not (t in {"integer", "number"} and isinstance(value, bool))
                    for t in expected
                    if t in types
                ):
                    raise ValueError(f"{path} 类型错误，需要 {'/'.join(expected)}")
                return
        if "enum" in schema and value not in schema["enum"]:
            raise ValueError(f"{path} 不是允许的选项")
        if expected == "integer" and isinstance(value, int) and not isinstance(value, bool):
            if value < schema.get("minimum", value) or value > schema.get("maximum", value):
                raise ValueError(f"{path} 超出允许范围")
        if expected in types and (
            not isinstance(value, types[expected])
            or (expected in {"integer", "number"} and isinstance(value, bool))
        ):
            raise ValueError(f"{path} 类型错误，需要 {expected}")
        if expected == "object":
            missing = set(schema.get("required", [])) - value.keys()
            if missing:
                raise ValueError(f"{path} 缺少参数：{', '.join(sorted(missing))}")
            properties = schema.get("properties", {})
            if schema.get("additionalProperties") is False and set(value) - properties.keys():
                raise ValueError(f"{path} 包含未声明的参数")
            for key, item in value.items():
                if key in properties:
                    cls.validate(properties[key], item, f"{path}.{key}")
        if expected == "string" and (
            not schema.get("minLength", 0) <= len(value.strip()) <= schema.get("maxLength", 1000000)
        ):
            raise ValueError(f"{path} 文本长度超出限制")
        if expected == "array":
            if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10000):
                raise ValueError(f"{path} 数组长度超出限制")
            for item in value:
                cls.validate(schema.get("items", {}), item, path + "[]")
