"""A scheduled one-step Studio plan of an agent with a prefetch list runs as one department event.

The plan run keeps the schedule and follows the event. Tools, memory, the unchanged-data check and the daily
limit stay with the department engine, so a model call is reserved once.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException

from dashboard.console.department import routing, store
from dashboard.console.studio_team import engine, plans
from dashboard.console.studio_team import state as st

LIFETIME = timedelta(hours=3)
EXPIRED = "Время ожидания истекло. Проверьте статус у Брокера"


async def start(seen: st.Row) -> bool:
    """Hand the queued run over to the department. False: the plan runs the ordinary Studio way."""
    if seen["trigger"] != "schedule" or len(seen["steps"]) != 1:
        return False
    step = seen["steps"][0]
    async with st.atomic():
        row = await st.require("run", seen["id"])
        if row["state"] != "queued":
            return True
        if not (await routing.grant(step["agent"])).get("prefetch"):
            return False
        plan = await st.require("plan", row["plan"])
        if row["revision"] != plan["rev"] or plan.get("archived"):
            await engine.change(row, "failed", "Процесс изменён. Нужен новый запуск")
            return True
        await plans.validate(row, await plans.roster())
        fixed = {"id": None, "rev": 0, "source": "schedule", "title": row["title"], "agent": step["agent"],
                 "prompt": step["prompt"], "plan": {"id": plan["id"], "rev": plan["rev"]}}
        if step.get("read_only"):
            fixed["plan"]["read_only"] = True
        if models := engine.model_order(step, row.get("sequence", 0)):
            fixed["plan"]["models"] = models
        # The conversation id does not depend on the hour: the next run reads the previous report.
        payload = {"conversation_id": f"plan:{plan['id']}", "started_at": row["at"],
                   "scheduled_at": row.get("scheduled_at") or row["at"]}
        event = await routing.accept("schedule", "plan", row["id"], payload, fixed=fixed,
                                     priority=row["priority"])
        await engine.change(row, "running", "Сервер собирает данные", department=event["id"])
    return True


async def stop(row: st.Row, message: str) -> int | None:
    """Cancel the event of the run inside `st.atomic()`. Returns the Broker job left to cancel."""
    event = await store.require(row["department"])
    if event["state"] not in routing.STOPPABLE:
        raise HTTPException(409, "Статус изменился. Обновите журнал")
    await routing.record(event, "cancelled", "control", message)
    return event["jobs"][-1] if event["state"] == "running" else None


async def _expire(seen: st.Row) -> None:
    async with st.atomic():
        event = await store.require(seen["department"])
        if event["state"] not in routing.STOPPABLE:
            return
        job = await stop(seen, EXPIRED)
        await engine.transition(seen, "failed", EXPIRED, jobs=event["jobs"])
    if job:
        await engine.cancel_quietly(job)


async def follow(seen: st.Row) -> None:
    """Copy the state of the event to the plan run. The answer stays in the event."""
    event = await store.require(seen["department"])
    jobs = event["jobs"]
    if event["state"] == "done":
        if seen["plan"] == "architect-review" and not event.get("unchanged"):
            await engine.finish_review(seen, event.get("answer") or "", jobs)
            return
        note = "Без изменений · модель не вызывалась" if event.get("unchanged") else "Итог готов"
        await engine.transition(seen, "done", note, jobs=jobs)
    elif event["state"] in ("failed", "cancelled", "unmatched"):
        state = "cancelled" if event["state"] == "cancelled" else "failed"
        await engine.transition(seen, state, event.get("error") or event["trace"][-1]["message"], jobs=jobs)
    elif (not (event["state"] in ("queued", "sending") and event.get("waits"))
          and datetime.now(UTC) - datetime.fromisoformat(event["at"]) > LIFETIME):
        await _expire(seen)
    elif jobs != seen["jobs"]:
        await engine.transition(seen, "running", "Задание принято Брокером", jobs=jobs)


async def answer(row: st.Row) -> str | None:
    event = await store.find(row["department"])
    return event.get("answer") if event else None
