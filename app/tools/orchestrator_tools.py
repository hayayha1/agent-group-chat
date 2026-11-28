from app.tools.builtin import TEXT, object_schema
from app.tools.gateway import Tool


def register_dispatch(gateway, orchestrator):
    item = object_schema(
        {
            "id": TEXT,
            "agent_id": TEXT,
            "title": TEXT,
            "instruction": TEXT,
            "depends_on": {"type": "array", "items": TEXT},
        },
        ["agent_id", "title", "instruction"],
    )
    gateway.register(
        Tool(
            "dispatch_subtasks",
            "并发派单。依赖使用本批次 id；若省略 id 则使用从 0 开始的索引字符串。",
            object_schema({"subtasks": {"type": "array", "minItems": 1, "maxItems": 20, "items": item}}),
            orchestrator.dispatch,
        )
    )
