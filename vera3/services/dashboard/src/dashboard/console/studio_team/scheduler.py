"""Single worker, UTC+7. Never replay an ambiguous submission after restart.

The worker always advances started runs (poll jobs, continue after approval, fail stale runs);
new runs by time are created only with CONSOLE_STUDIO_SCHEDULER=1. One dashboard process.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from vera_shared.llm.usage_receipts import save_receipt

from dashboard.console import studio_broker
from dashboard.console.department import plan_runs, worker
from dashboard.console.finance.calendar_api import nightly_tick
from dashboard.console.studio_team import engine, plans
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
INTERVAL_S = 8
FLAG = "CONSOLE_STUDIO_SCHEDULER"
BUSY = ("queued", "sending", "running", "review")


async def _due_one(item: st.Row, now: str) -> None:
    async with st.atomic():
        plan = await st.require("plan", item["id"])
        if plan["next"] != item["next"] or not plan["enabled"]:
            return
        key = uuid5(NAMESPACE_URL, f"studio:{plan['id']}:{plan['next']}")
        planned = datetime.fromisoformat(plan["next"])
        if any(r["plan"] == plan["id"] and r["revision"] == plan["rev"] and r["state"] in BUSY
               for r in await st.recent_runs()):
            await st.put("plan", plan["id"], {**plan, "next": plans.next_time(plan), "last_skip": now})
            return
        row = await engine.enqueue(plan, str(key), "schedule")
        if datetime.now(UTC) - planned > timedelta(minutes=10):
            await engine.change(row, "failed", "Пропущено во время простоя. Повтор не отправлен")
        await st.put("plan", plan["id"], {**plan, "next": plans.next_time(plan)})


async def due() -> None:
    now = st.clock()
    for item in await st.rows("plan"):
        if item.get("archived") or not item["enabled"] or not item.get("next") or item["next"] > now:
            continue
        await _due_one(item, now)


async def poll(row: st.Row) -> None:
    result = await studio_broker.job_detail(row["jobs"][-1])
    if result.get("status") == "done":
        await save_receipt("vera-studio", row["jobs"][-1], result, agent=result.get("agent"))
        await engine.advance(row)
    elif result.get("status") in ("cancelled", "error"):
        await engine.transition(row, "failed", "Задание остановлено или завершилось ошибкой")


async def _step(row: st.Row) -> None:
    elapsed = datetime.now(UTC) - datetime.fromisoformat(row["updated"])
    if row["state"] == "queued":
        if not await plan_runs.start(row):
            await engine.dispatch(row["id"])
    elif row.get("department"):
        await plan_runs.follow(row)
    elif row["state"] == "sending" and elapsed > timedelta(minutes=3):
        await engine.transition(row, "failed", "Подтверждение потеряно. Проверьте Брокер перед повтором")
    elif row["state"] == "running":
        if elapsed > timedelta(hours=3):
            await engine.transition(row, "failed", "Время ожидания истекло. Проверьте статус у Брокера")
        else:
            await poll(row)


async def _fail(row: st.Row, exc: Exception) -> None:
    http = isinstance(exc, HTTPException)
    async with st.atomic():
        current = await st.require("run", row["id"])
        if current["state"] == "running" and (not http or exc.status_code >= 500):
            return
        if current["state"] not in ("running", "sending", "queued"):
            return
        # A used-up daily limit passes by itself, so the plan stays on for the next hour.
        refused = http and exc.status_code in (409, 422) and not isinstance(exc, engine.LimitReached)
        if refused and current["trigger"] == "schedule":
            plan = await st.require("plan", current["plan"])
            if plan["rev"] == current["revision"] and plan["enabled"]:
                await st.put("plan", plan["id"], {**plan, "enabled": False, "next": None})
        await engine.change(current, "failed", str(exc.detail) if http
                            else "Не удалось выполнить шаг. Проверьте соединение")


async def advance_runs() -> None:
    for row in reversed(await st.rows("run", pending=True)):
        try:
            await _step(row)
        except Exception as exc:
            await _fail(row, exc)


def schedule_enabled() -> bool:
    return os.environ.get(FLAG, "0").strip() == "1"


async def tick(*, schedule: bool | None = None) -> None:
    await nightly_tick()  # independent flag: does not enable Studio agent schedules
    enabled = schedule_enabled() if schedule is None else schedule
    if enabled:
        await due()
    await advance_runs()
    await worker.tick(schedule=enabled)


async def loop() -> None:
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Studio scheduler: %s", type(exc).__name__)
        await asyncio.sleep(INTERVAL_S)


def start_scheduler() -> asyncio.Task[None]:
    log.info("Studio worker started, schedules %s", "on" if schedule_enabled() else "off")
    return asyncio.create_task(loop(), name="studio-worker")


async def stop_scheduler(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
