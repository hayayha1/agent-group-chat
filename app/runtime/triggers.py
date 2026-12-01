"""Persistent event scheduling; all executions pass through the ordinary orchestrator."""

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from croniter import croniter

from app.db.models import Trigger, TriggerRun, Task, now


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def next_due(trigger, settings, base=None):
    base = aware(base or now())
    if trigger.interval_seconds:
        return base + timedelta(seconds=trigger.interval_seconds)
    if trigger.cron_expr:
        return (
            croniter(trigger.cron_expr, base.astimezone(ZoneInfo(settings.trigger_timezone)))
            .get_next(datetime)
            .astimezone(timezone.utc)
        )
    return None


class TriggerScheduler:
    def __init__(self, db, orchestrator, settings):
        self.db, self.orchestrator, self.settings = db, orchestrator, settings
        self.loop = None
        self.jobs = {}
        self.locks = {}

    def start(self):
        self.loop = asyncio.create_task(self.run_loop())

    async def run_loop(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                import logging

                logging.getLogger(__name__).exception("Trigger scheduling failed")
            await asyncio.sleep(15)

    async def tick(self, at=None):
        at = aware(at or now())
        # Wake any long-running tasks suspended in waiting_event whose wake_at has arrived.
        for task in self.db.list(Task, Task.status == "waiting_event"):
            wake_at_raw = (task.wait_event or {}).get("wake_at")
            if not wake_at_raw:
                continue
            try:
                wake_at = aware(datetime.fromisoformat(str(wake_at_raw).replace("Z", "+00:00")))
            except ValueError:
                continue
            if wake_at <= at:
                try:
                    await self.orchestrator.wake_task(
                        task.id,
                        payload={"trigger": "scheduled_wakeup", "scheduled_for": wake_at_raw},
                        source="scheduler",
                    )
                except Exception:
                    pass
        for trigger in self.db.list(Trigger):
            active = self.db.get(Task, trigger.last_task_id) if trigger.last_task_id else None
            if active and active.status not in {"done", "failed", "cancelled"}:
                if trigger.id not in self.jobs:
                    run = next(
                        (
                            row
                            for row in self.db.list(TriggerRun, TriggerRun.trigger_id == trigger.id)
                            if row.task_id == active.id and row.status == "running"
                        ),
                        None,
                    )
                    if run:
                        self.track(trigger.id, self.complete(trigger.id, run.id, active.id))
                continue
            if trigger.enabled and trigger.kind == "cron":
                if trigger.next_run_at is None:
                    trigger.next_run_at = next_due(
                        trigger, self.settings, trigger.last_run_at or trigger.created_at
                    )
                    self.db.save(trigger)
                if aware(trigger.next_run_at) <= at:
                    try:
                        await self.fire(trigger.id)
                    except (ValueError, LookupError):
                        pass

    def track(self, id_, coroutine):
        job = asyncio.create_task(coroutine)
        self.jobs[id_] = job

        def cleanup(done):
            if self.jobs.get(id_) is done:
                self.jobs.pop(id_, None)
            if not done.cancelled():
                done.exception()

        job.add_done_callback(cleanup)

    async def fire(self, id_, payload=None):
        async with self.locks.setdefault(id_, asyncio.Lock()):
            trigger = self.db.get(Trigger, id_)
            if not trigger:
                raise LookupError("触发器不存在")
            if id_ in self.jobs or (
                trigger.last_task_id
                and self.db.get(Task, trigger.last_task_id)
                and self.db.get(Task, trigger.last_task_id).status not in {"done", "failed", "cancelled"}
            ):
                raise ValueError("上一次触发仍在执行或等待人工处理")
            trigger.last_run_at = now()
            trigger.next_run_at = next_due(trigger, self.settings)
            trigger.last_status = "running"
            self.db.save(trigger)
            run = self.db.save(TriggerRun(trigger_id=id_))
            try:
                task = await self.orchestrator.submit_triggered(trigger, payload)
                trigger.last_task_id = task.id
                self.db.save(trigger)
                run.task_id = task.id
                self.db.save(run)
            except Exception as exc:
                trigger.last_status = "failed"
                trigger.last_summary = str(exc)[:2000]
                self.db.save(trigger)
                run.status = "failed"
                run.summary = trigger.last_summary
                self.db.save(run)
                raise ValueError(str(exc)) from exc
            self.track(id_, self.complete(id_, run.id, task.id))
            return task

    async def complete(self, id_, run_id, task_id):
        task = await self.orchestrator.wait(task_id)
        trigger = self.db.get(Trigger, id_)
        run = self.db.get(TriggerRun, run_id)
        if trigger:
            trigger.last_status = task.status
            trigger.last_summary = (task.result or "")[:4000]
            self.db.save(trigger)
        if run:
            run.status = task.status
            run.summary = (task.result or "")[:4000]
            self.db.save(run)
        if trigger:
            await self.orchestrator.emit(trigger.room_id, "triggers_updated")

    async def shutdown(self):
        workers = [self.loop, *self.jobs.values()]
        for worker in workers:
            if worker:
                worker.cancel()
        await asyncio.gather(*(worker for worker in workers if worker), return_exceptions=True)
