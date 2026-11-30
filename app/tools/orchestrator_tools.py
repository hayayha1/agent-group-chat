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
            "context_mode": {"type": "string", "enum": ["isolated", "snapshot"]},
            "acceptance_criteria": {
                "type": "array",
                "maxItems": 20,
                "items": {"type": "string", "minLength": 1, "maxLength": 300},
            },
            "steps": {
                "type": "array",
                "maxItems": 20,
                "items": {"type": "string", "minLength": 1, "maxLength": 240},
            },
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
    gateway.register(
        Tool(
            "plan_steps",
            "为当前任务规划步骤；已有计划时返回现有清单，不重置进度。",
            object_schema(
                {
                    "steps": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 20,
                        "items": {"type": "string", "minLength": 1, "maxLength": 240},
                    }
                }
            ),
            orchestrator.plan_steps,
        )
    )
    gateway.register(
        Tool(
            "update_step",
            "更新当前任务的一个步骤。完成后自动推进下一个步骤。",
            object_schema(
                {
                    "step_id": TEXT,
                    "status": {
                        "type": "string",
                        "enum": ["in_progress", "done", "failed", "blocked", "waiting"],
                    },
                    "reason": {"type": "string", "maxLength": 1000},
                },
                ["step_id", "status"],
            ),
            orchestrator.update_step,
        )
    )
