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
            "max_steps": {"type": "integer", "minimum": 4, "maximum": 40},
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
    step_item = object_schema(
        {
            "step_id": TEXT,
            "status": {
                "type": "string",
                "enum": ["in_progress", "done", "failed", "blocked", "waiting"],
            },
            "reason": {"type": "string", "maxLength": 1000},
        },
        ["step_id", "status"],
    )
    gateway.register(
        Tool(
            "update_step",
            "更新当前任务的一个或多个步骤（支持传 updates 数组批量更新）。禁止单独占一轮只调 update_step，应与下一个业务工具同轮并发调用。",
            object_schema(
                {
                    "step_id": TEXT,
                    "status": {
                        "type": "string",
                        "enum": ["in_progress", "done", "failed", "blocked", "waiting"],
                    },
                    "reason": {"type": "string", "maxLength": 1000},
                    "updates": {"type": "array", "minItems": 1, "maxItems": 20, "items": step_item},
                },
                [],
            ),
            orchestrator.update_step,
        )
    )
    gateway.register(
        Tool(
            "wait_for_event",
            "主动挂起当前任务，等待外部事件、异步回调、定时唤醒或外部资源（如文件上传/部署/审批流）就绪后再从断点继续执行。",
            object_schema(
                {
                    "event_key": {"type": "string", "minLength": 1, "maxLength": 120},
                    "reason": {"type": "string", "minLength": 1, "maxLength": 500},
                    "delay_seconds": {"type": "integer", "minimum": 1, "maximum": 2592000},
                    "wake_at": {"type": "string", "minLength": 1, "maxLength": 64},
                    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 2592000},
                },
                ["event_key", "reason"],
            ),
            orchestrator.wait_for_event_tool,
        )
    )
