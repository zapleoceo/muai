"""Single worker, UTC+7. Recover interrupted submissions with the saved Broker request.

The worker always advances started runs (poll jobs, continue after approval, fail stale runs);
new runs by time are created only with CONSOLE_STUDIO_SCHEDULER=1. One process: `dashboard.background`.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from vera_shared import beer_ai, flags
from vera_shared.db import beer_ai_delivery
from vera_shared.llm.usage_receipts import save_receipt

from dashboard.console import studio_broker
from dashboard.console.department import (
    editor_alert,
    editor_media,
    plan_runs,
    role_worker,
    worker,
)
from dashboard.console.department import sending as department_sending
from dashboard.console.finance.calendar_api import nightly_tick
from dashboard.console.finance.estimates_nightly import estimates_tick
from dashboard.console.studio_team import engine, schedule, sending
from dashboard.console.studio_team import state as st
from dashboard.loops import pause

log = logging.getLogger(__name__)
INTERVAL_S = 8
FLAG = "CONSOLE_STUDIO_SCHEDULER"


_DAILY_INSTRUCTION = (
    "\n\nЭтот слот BEER AI — один выпуск за предыдущие 24 часа по ICT, не недельная подборка. "
    "Выбери не больше одной сильной, вовлекающей и проверяемой главной новости о практическом AI. "
    "Нет достойной новости — закончи без обложки и публикации. Не повторяй вчерашнее. "
    "Различай первоисточник, независимое освещение и обсуждение; дата обсуждения не доказывает свежесть новости. Подлинный пост X — первоисточник только точного заявления автора, если есть permalink, дата и подтверждённое авторство. "
    "Сначала текст и ссылки на конкретные источники, затем обложка по главной мысли, "
    "публикация только в @aibeernhatrang. Если источник недоступен, не выдумывай факты."
)


async def _daily_due(plan: st.Row, now: str) -> None:
    """The existing plan has one latest due slot, not a backlog of historical editions."""
    clock = datetime.fromisoformat(now)
    slot = beer_ai.edition_end(clock, "daily")
    due = datetime.fromisoformat(plan["next"])
    if plan.get("time") != "11:00" or plan.get("tz") not in (None, "", "Asia/Ho_Chi_Minh") or due > slot:
        return  # wrong configuration; never launch a differently timed edition
    key = uuid5(NAMESPACE_URL, f"studio:{plan['id']}:{slot.astimezone(UTC).isoformat(timespec='seconds')}")
    if not await st.scheduled_run(plan["id"], slot):
        if await st.plan_busy(plan["id"]):
            return  # retry admission within the same slot; do not silently move the schedule
        steps = [{**step, "prompt": step["prompt"] + _DAILY_INSTRUCTION}
                 if step["agent"] == "staff-beer-ai" else step for step in plan["steps"]]
        run = await engine.enqueue({**plan, "steps": steps, "next": slot.astimezone(UTC).isoformat(timespec="seconds")},
                                   str(key), "schedule")
        run = await st.put("run", run["id"], {**run, "cadence": "daily"})
        edition = slot.date().isoformat()
        existing = await st.find(beer_ai.POST_KIND, beer_ai.post_key(edition, beer_ai.CHANNEL))
        if existing or await beer_ai_delivery.occupied(edition, clock):
            await engine.change(run, "done", "Выпуск уже учтён; повторной публикации не будет")
    await st.put("plan", plan["id"], {**plan, "next": schedule.next_time(plan, clock)})


async def _due_one(plan: st.Row, now: str) -> None:
    if plan["id"] == beer_ai.PLAN:
        if beer_ai.cadence() == "daily":
            if plan["trigger"] == "daily":
                await _daily_due(plan, now)
            return
        if plan["trigger"] == "daily":
            return  # fail closed during a partial cadence cutover
    key = uuid5(NAMESPACE_URL, f"studio:{plan['id']}:{plan['next']}")
    if await st.plan_busy(plan["id"]):
        await st.put("plan", plan["id"], {**plan, "next": schedule.next_time(plan), "last_skip": now})
        return
    await engine.enqueue(plan, str(key), "schedule")
    await st.put("plan", plan["id"], {**plan, "next": schedule.next_time(plan)})


async def due() -> None:
    await schedule.admit_due("plan", st.clock(), _due_one)


async def poll(row: st.Row) -> None:
    result = await studio_broker.job_detail(row["jobs"][-1])
    note = {"runtime": result["runtime"]} if result.get("runtime") else None
    if result.get("status") == "done":
        await save_receipt("vera-studio", row["jobs"][-1], result, agent=result.get("agent"), note=note)
        if row.get("plan") == "architect-review":
            await engine.finish_review(row, result.get("text") or "", row["jobs"])
        else:
            await engine.advance(row)
    elif result.get("status") in ("cancelled", "failed", "error"):
        await save_receipt("vera-studio", row["jobs"][-1], result, agent=result.get("agent"), success=False, note=note)
        if (result.get("status") != "cancelled" and result.get("error_code") == "quota_exhausted"):
            if not row.get("model_retry"):
                message, seconds = role_worker.quota_wait(result)
                await _retry(row, message, seconds, model_retry=None)
                return
            await _retry(row, "Квота модели исчерпана, переход к следующей", 0,
                         model_retry=row["model_retry"])
            return
        await engine.transition(row, "failed", "Задание остановлено или завершилось ошибкой")


async def _step(row: st.Row) -> None:
    if row.get("cadence") == "daily":
        edition = beer_ai.edition_of(datetime.fromisoformat(row["scheduled_at"]), "daily")
        if not beer_ai.current_edition(edition, "daily", datetime.fromisoformat(st.clock())):
            # Do not start an expired editorial edition after downtime or a quota wait.
            # In-flight uncertain submissions keep the original recovery path and send guard.
            if row.get("department"):
                await plan_runs._expire(row)
                latest = await st.require("run", row["id"])
                if latest["state"] == "running":
                    await plan_runs.follow(latest)
                return
            if row["state"] == "queued" and not row.get("submission"):
                await engine.transition(row, "failed", "Сутки выпуска прошли; прежний запуск не повторяется")
                return
    if (row.get("due") or "") > st.clock():
        return
    elapsed = datetime.now(UTC) - datetime.fromisoformat(row["updated"])
    if row["state"] == "queued":
        if not await plan_runs.start(row):
            await engine.dispatch(row["id"])
    elif row.get("department"):
        await plan_runs.follow(row)
    elif row["state"] == "sending" and elapsed > timedelta(minutes=3):
        await sending.recover(row)
    elif row["state"] == "running":
        if elapsed > timedelta(hours=3):
            if await engine.cancel_quietly(row["jobs"][-1]):
                await engine.transition(row, "failed", "Время ожидания истекло. Отмена передана Брокеру")
        else:
            await poll(row)


async def _retry(row: st.Row, message: str, seconds: int, **updates: object) -> None:
    await engine.transition(row, "queued", message, due=department_sending.after(seconds),
                            retries=row.get("retries", 0) + 1, submission=None, **updates)


async def _fail(row: st.Row, exc: Exception) -> None:
    http = isinstance(exc, HTTPException)
    async with st.atomic():
        current = await st.require("run", row["id"])
        if current["state"] == "running" and (not http or exc.status_code >= 500):
            return
        if current["state"] not in ("running", "sending", "queued"):
            return
        if current["state"] == "sending" and current.get("submission") and (
                not http or exc.status_code >= 500 or exc.status_code in department_sending.TEMPORARY
                or isinstance(exc, studio_broker.BrokerError) and exc.status is None):
            log.warning("Studio send %s awaits confirmation: %s", row["id"], exc)
            seconds = (role_worker.quota_wait({})[1] if http and exc.status_code == 429
                       else department_sending.PAUSE)
            await engine.change(current, "sending", "Брокер не подтвердил запрос. Повтор с прежним ключом",
                                due=department_sending.after(seconds))
            return
        if (not http or exc.status_code >= 500 or exc.status_code in (408, 429)
                or isinstance(exc, studio_broker.BrokerError) and exc.status is None):
            message = "Временный сбой. Запуск повторится"
            seconds = department_sending.PAUSE
            if http and exc.status_code == 429:
                message, seconds = role_worker.quota_wait({})
            await _retry(current, message, seconds)
            return
        await engine.change(current, "failed", str(exc.detail) if http
                            else f"Не удалось выполнить шаг: {exc}")


async def advance_runs() -> None:
    for row in reversed(await st.rows("run", pending=True)):
        try:
            await _step(row)
        except Exception as exc:
            log.warning("Studio run %s failed: %s", row["id"], exc)
            try:
                await _fail(row, exc)
            except Exception:
                log.exception("Studio run %s failure could not be recorded", row["id"])


def schedule_enabled() -> bool:
    return flags.on(FLAG)


async def tick(*, schedule: bool | None = None) -> None:
    enabled = schedule_enabled() if schedule is None else schedule
    steps = [nightly_tick, estimates_tick]
    if enabled:
        steps.append(due)
    steps.extend((advance_runs, lambda: worker.tick(schedule=enabled), editor_media.advance, editor_alert.check))
    for step in steps:
        try:
            await step()
        except Exception:
            log.exception("Studio scheduler step %s failed", step.__qualname__)


async def loop() -> None:
    log.info("Studio worker started, schedules %s", "on" if schedule_enabled() else "off")
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Studio scheduler: %s", exc)
        await pause(INTERVAL_S)
