"""Structured end-to-end tracing and audit logging for multi-agent runs."""

from datetime import datetime, timedelta, timezone
import json

from sqlalchemy import desc
from sqlmodel import Session, select

from app.db.models import Agent, AuditSpan, Task, now

SECRET_KEYS = {"api_key", "image_api_key", "search_api_key", "token", "secret", "password", "authorization"}
TOKEN_COUNT_KEYS = {"cached_tokens", "prompt_tokens", "completion_tokens", "input_tokens", "output_tokens"}


def _aware(value: datetime | None) -> datetime:
    if value is None:
        return now()
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _sanitize(value, depth=0):
    if depth > 4:
        return "..."
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:30]:
            lower_k = str(k).lower()
            if lower_k not in TOKEN_COUNT_KEYS and any(secret in lower_k for secret in SECRET_KEYS):
                out[k] = "***"
            else:
                out[k] = _sanitize(v, depth + 1)
        return out
    if isinstance(value, list):
        return [_sanitize(item, depth + 1) for item in value[:20]]
    if isinstance(value, str):
        return value if len(value) <= 600 else value[:600] + "…"
    return value


def _summarize_tool(name: str, arguments: dict | None, result) -> str:
    args = arguments if isinstance(arguments, dict) else {}
    hint = ""
    for key in ("query", "url", "command", "path", "paths", "title", "step_id"):
        if key in args and args[key]:
            val = args[key]
            hint = ", ".join(str(x) for x in val[:3]) if isinstance(val, list) else str(val)
            break
    if not hint and name == "dispatch_subtasks" and isinstance(args.get("subtasks"), list):
        hint = f"派发 {len(args['subtasks'])} 个子任务"
    if not hint and name == "plan_steps" and isinstance(args.get("steps"), list):
        hint = f"规划 {len(args['steps'])} 个步骤"
    prefix = f"{name}: {hint}" if hint else name
    if isinstance(result, dict) and result.get("error"):
        return f"{prefix} → 错误: {str(result['error'])[:160]}"
    return prefix[:240]


class Tracer:
    def __init__(self, db):
        self.db = db

    def trace_id_for(self, task_id: str | None) -> str:
        if not task_id:
            return ""
        seen = set()
        current = self.db.get(Task, task_id)
        while current and current.parent_id and current.parent_id not in seen:
            seen.add(current.id)
            parent = self.db.get(Task, current.parent_id)
            if not parent:
                break
            current = parent
        return current.id if current else task_id

    def record(
        self,
        *,
        room_id: str,
        task_id: str,
        agent_id: str,
        kind: str,
        name: str = "",
        status: str = "ok",
        step: int = 0,
        duration_ms: int = 0,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        summary: str = "",
        detail: dict | None = None,
        trace_id: str | None = None,
        parent_task_id: str | None = None,
    ) -> AuditSpan:
        end_ts = _aware(ended_at)
        dur = max(0, int(duration_ms or 0))
        start_ts = _aware(started_at) if started_at else end_ts - timedelta(milliseconds=dur)
        if started_at and ended_at and duration_ms == 0:
            dur = max(0, int((end_ts - start_ts).total_seconds() * 1000))
        resolved_trace = trace_id or self.trace_id_for(task_id)
        if parent_task_id is None and task_id:
            task = self.db.get(Task, task_id)
            parent_task_id = task.parent_id if task else None
        span = AuditSpan(
            trace_id=resolved_trace or task_id,
            room_id=room_id,
            task_id=task_id,
            parent_task_id=parent_task_id,
            agent_id=agent_id,
            kind=kind,
            name=name[:120],
            status=status[:32],
            step=int(step or 0),
            started_at=start_ts,
            ended_at=end_ts,
            duration_ms=dur,
            input_tokens=int(input_tokens or 0),
            output_tokens=int(output_tokens or 0),
            summary=(summary or name)[:300],
            detail=_sanitize(detail or {}),
        )
        return self.db.save(span)

    def record_tool_result(self, task: Task, event: dict, step: int = 0) -> AuditSpan:
        name = str(event.get("name") or "tool")
        arguments = event.get("arguments") if isinstance(event.get("arguments"), dict) else {}
        result = event.get("result")
        is_error = isinstance(result, dict) and bool(result.get("error"))
        summary = _summarize_tool(name, arguments, result)
        detail = {
            "arguments": arguments,
            "call_id": event.get("call_id"),
            "concurrent": bool(event.get("concurrent")),
        }
        if is_error:
            detail["error"] = str(result.get("error"))[:500]
        elif result is not None:
            raw = json.dumps(result, ensure_ascii=False, default=str) if not isinstance(result, str) else result
            detail["result_preview"] = raw[:500]
        return self.record(
            room_id=task.room_id,
            task_id=task.id,
            parent_task_id=task.parent_id,
            agent_id=task.owner_agent,
            kind="tool",
            name=name,
            status="error" if is_error else "ok",
            step=step,
            duration_ms=int(event.get("elapsed_ms") or 0),
            summary=summary,
            detail=detail,
        )

    def record_model_timing(self, task: Task, event: dict, model_name: str = "") -> AuditSpan:
        step = int(event.get("step") or 0)
        elapsed = int(event.get("elapsed_ms") or 0)
        first_ms = event.get("first_text_ms")
        in_tok = int(event.get("input_tokens") or 0)
        out_tok = int(event.get("output_tokens") or 0)
        cached_tok = int(event.get("cached_tokens") or 0)
        name = str(event.get("model") or model_name or "llm")
        parts = [f"第 {step} 步推理"]
        if first_ms is not None:
            parts.append(f"首字 {first_ms}ms")
        if in_tok or out_tok:
            parts.append(f"Token {in_tok}/{out_tok}")
        return self.record(
            room_id=task.room_id,
            task_id=task.id,
            parent_task_id=task.parent_id,
            agent_id=task.owner_agent,
            kind="llm",
            name=name,
            status="ok",
            step=step,
            duration_ms=elapsed,
            input_tokens=in_tok,
            output_tokens=out_tok,
            summary=" · ".join(parts),
            detail={"first_text_ms": first_ms, "model": name, "cached_tokens": cached_tok},
        )

    def record_compaction(self, task: Task, event: dict, step: int = 0) -> AuditSpan:
        method = str(event.get("method") or "fold")
        before = int(event.get("chars_before") or 0)
        after = int(event.get("chars_after") or 0)
        dropped = int(event.get("dropped") or 0)
        elapsed = int(event.get("elapsed_ms") or 0)
        return self.record(
            room_id=task.room_id,
            task_id=task.id,
            parent_task_id=task.parent_id,
            agent_id=task.owner_agent,
            kind="compaction",
            name=f"compact_run:{method}",
            status="ok",
            step=step,
            duration_ms=elapsed,
            summary=f"上下文压缩({method}): {before} → {after} 字符（丢弃 {dropped} 条）",
            detail={"method": method, "chars_before": before, "chars_after": after, "dropped": dropped},
        )

    def _agent_names(self) -> dict[str, str]:
        return {a.id: a.name for a in self.db.list(Agent)}

    def list_traces(self, room_id: str | None = None, limit: int = 40) -> list[dict]:
        limit = max(1, min(limit, 100))
        with Session(self.db.engine) as session:
            stmt = select(Task).where(Task.parent_id.is_(None))
            if room_id:
                stmt = stmt.where(Task.room_id == room_id)
            roots = list(session.exec(stmt.order_by(desc(Task.created_at)).limit(limit)))
            root_ids = [r.id for r in roots]
            if not root_ids:
                return []
            spans = list(session.exec(select(AuditSpan).where(AuditSpan.trace_id.in_(root_ids))))
            children = list(session.exec(select(Task).where(Task.parent_id.in_(root_ids))))
        names = self._agent_names()
        by_trace: dict[str, list[AuditSpan]] = {}
        for s in spans:
            by_trace.setdefault(s.trace_id, []).append(s)
        child_count: dict[str, int] = {}
        for c in children:
            child_count[c.parent_id] = child_count.get(c.parent_id, 0) + 1
        rows = []
        for root in roots:
            trace_spans = by_trace.get(root.id, [])
            start = _aware(root.created_at)
            end = _aware(root.updated_at) if root.status in {"done", "failed", "cancelled"} else now()
            wall_ms = max(0, int((end - start).total_seconds() * 1000))
            llm_ms = sum(s.duration_ms for s in trace_spans if s.kind == "llm")
            tool_ms = sum(s.duration_ms for s in trace_spans if s.kind == "tool")
            compaction_ms = sum(s.duration_ms for s in trace_spans if s.kind == "compaction")
            approval_ms = sum(s.duration_ms for s in trace_spans if s.kind == "approval")
            rows.append(
                {
                    "trace_id": root.id,
                    "room_id": root.room_id,
                    "title": root.title,
                    "owner_agent": root.owner_agent,
                    "owner_name": names.get(root.owner_agent, root.owner_agent),
                    "status": root.status,
                    "created_at": start.isoformat(),
                    "updated_at": _aware(root.updated_at).isoformat(),
                    "wall_ms": wall_ms,
                    "llm_ms": llm_ms,
                    "tool_ms": tool_ms,
                    "compaction_ms": compaction_ms,
                    "approval_ms": approval_ms,
                    "input_tokens": sum(s.input_tokens for s in trace_spans),
                    "output_tokens": sum(s.output_tokens for s in trace_spans),
                    "span_count": len(trace_spans),
                    "child_count": child_count.get(root.id, 0),
                    "error_count": sum(1 for s in trace_spans if s.status == "error" or s.kind == "error"),
                }
            )
        return rows

    def get_trace(self, trace_id: str) -> dict | None:
        root = self.db.get(Task, trace_id)
        if not root:
            return None
        resolved_id = self.trace_id_for(trace_id)
        if resolved_id != trace_id:
            root = self.db.get(Task, resolved_id) or root
        with Session(self.db.engine) as session:
            spans = list(
                session.exec(
                    select(AuditSpan)
                    .where(AuditSpan.trace_id == root.id)
                    .order_by(AuditSpan.started_at, AuditSpan.ended_at)
                )
            )
            all_room_tasks = list(session.exec(select(Task).where(Task.room_id == root.room_id)))
        names = self._agent_names()
        ids = {root.id}
        while extra := {t.id for t in all_room_tasks if t.parent_id in ids} - ids:
            ids.update(extra)
        related_tasks = sorted(
            (t for t in all_room_tasks if t.id in ids),
            key=lambda t: (_aware(t.created_at), t.id),
        )
        origin = _aware(root.created_at)
        if spans:
            earliest = min(_aware(s.started_at) for s in spans)
            if earliest < origin:
                origin = earliest
        end = _aware(root.updated_at) if root.status in {"done", "failed", "cancelled"} else now()
        if spans:
            latest = max(_aware(s.ended_at) for s in spans)
            if latest > end:
                end = latest
        wall_ms = max(1, int((end - origin).total_seconds() * 1000))
        task_titles = {t.id: t.title for t in related_tasks}
        serialized_spans = []
        for s in spans:
            offset_ms = max(0, int((_aware(s.started_at) - origin).total_seconds() * 1000))
            serialized_spans.append(
                {
                    "id": s.id,
                    "trace_id": s.trace_id,
                    "task_id": s.task_id,
                    "task_title": task_titles.get(s.task_id, ""),
                    "parent_task_id": s.parent_task_id,
                    "agent_id": s.agent_id,
                    "agent_name": names.get(s.agent_id, s.agent_id),
                    "kind": s.kind,
                    "name": s.name,
                    "status": s.status,
                    "step": s.step,
                    "started_at": _aware(s.started_at).isoformat(),
                    "ended_at": _aware(s.ended_at).isoformat(),
                    "offset_ms": offset_ms,
                    "duration_ms": s.duration_ms,
                    "input_tokens": s.input_tokens,
                    "output_tokens": s.output_tokens,
                    "summary": s.summary,
                    "detail": s.detail,
                }
            )
        breakdown = {
            "wall_ms": wall_ms,
            "llm_ms": sum(s.duration_ms for s in spans if s.kind == "llm"),
            "tool_ms": sum(s.duration_ms for s in spans if s.kind == "tool"),
            "compaction_ms": sum(s.duration_ms for s in spans if s.kind == "compaction"),
            "approval_ms": sum(s.duration_ms for s in spans if s.kind == "approval"),
            "input_tokens": sum(s.input_tokens for s in spans),
            "output_tokens": sum(s.output_tokens for s in spans),
            "span_count": len(spans),
            "error_count": sum(1 for s in spans if s.status == "error" or s.kind == "error"),
        }
        return {
            "trace_id": root.id,
            "room_id": root.room_id,
            "title": root.title,
            "owner_agent": root.owner_agent,
            "owner_name": names.get(root.owner_agent, root.owner_agent),
            "status": root.status,
            "created_at": _aware(root.created_at).isoformat(),
            "updated_at": _aware(root.updated_at).isoformat(),
            "breakdown": breakdown,
            "tasks": [
                {
                    "id": t.id,
                    "parent_id": t.parent_id,
                    "title": t.title,
                    "owner_agent": t.owner_agent,
                    "owner_name": names.get(t.owner_agent, t.owner_agent),
                    "status": t.status,
                    "duration_ms": max(
                        0,
                        int(
                            (
                                (
                                    _aware(t.updated_at)
                                    if t.status in {"done", "failed", "cancelled"}
                                    else now()
                                )
                                - _aware(t.created_at)
                            ).total_seconds()
                            * 1000
                        ),
                    ),
                }
                for t in related_tasks
            ],
            "spans": serialized_spans,
        }

    def list_audit(
        self,
        *,
        room_id: str | None = None,
        kind: str | None = None,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        limit = max(1, min(limit, 300))
        with Session(self.db.engine) as session:
            stmt = select(AuditSpan)
            if room_id:
                stmt = stmt.where(AuditSpan.room_id == room_id)
            if kind:
                stmt = stmt.where(AuditSpan.kind == kind)
            if agent_id:
                stmt = stmt.where(AuditSpan.agent_id == agent_id)
            if status:
                stmt = stmt.where(AuditSpan.status == status)
            rows = list(session.exec(stmt.order_by(desc(AuditSpan.started_at)).limit(limit)))
        names = self._agent_names()
        return [
            {
                "id": s.id,
                "trace_id": s.trace_id,
                "room_id": s.room_id,
                "task_id": s.task_id,
                "agent_id": s.agent_id,
                "agent_name": names.get(s.agent_id, s.agent_id),
                "kind": s.kind,
                "name": s.name,
                "status": s.status,
                "step": s.step,
                "started_at": _aware(s.started_at).isoformat(),
                "ended_at": _aware(s.ended_at).isoformat(),
                "duration_ms": s.duration_ms,
                "input_tokens": s.input_tokens,
                "output_tokens": s.output_tokens,
                "summary": s.summary,
                "detail": s.detail,
            }
            for s in rows
        ]
