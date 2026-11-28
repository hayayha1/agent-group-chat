import inspect
from dataclasses import dataclass


class ApprovalRequired(Exception):
    pass


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: object
    policy: str = "allow"

    def schema(self):
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


class ToolGateway:
    def __init__(self):
        self.tools = {}

    def register(self, tool):
        if tool.policy not in {"allow", "ask", "block"}:
            raise ValueError("工具策略必须是 allow、ask 或 block")
        self.tools[tool.name] = tool

    def schemas(self, agent):
        return [
            t.schema()
            for t in self.tools.values()
            if t.name in agent.allowed_tools
            and t.policy != "block"
            and (t.name != "dispatch_subtasks" or agent.id == "manager")
        ]

    async def execute(self, agent, name, arguments, context=None, bypass_ask=False):
        tool = self.tools.get(name)
        if not tool or name not in agent.allowed_tools or tool.policy == "block":
            raise PermissionError(f"工具不允许执行：{name}")
        if name == "dispatch_subtasks" and agent.id != "manager":
            raise PermissionError("只有总管家可以派单")
        if not isinstance(arguments, dict):
            raise ValueError("工具参数必须为对象")
        self.validate(tool.parameters, arguments)
        if (tool.policy == "ask" or agent.autonomy == "ask_first") and not bypass_ask:
            raise ApprovalRequired(name)
        value = tool.handler(arguments, context or {})
        return await value if inspect.isawaitable(value) else value

    @classmethod
    def validate(cls, schema, value, path="arguments"):
        types = {"object": dict, "array": list, "string": str, "boolean": bool, "integer": int}
        expected = schema.get("type")
        if expected in types and (
            not isinstance(value, types[expected]) or expected == "integer" and isinstance(value, bool)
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
        if expected == "array":
            if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10000):
                raise ValueError(f"{path} 数组长度超出限制")
            for item in value:
                cls.validate(schema.get("items", {}), item, path + "[]")
