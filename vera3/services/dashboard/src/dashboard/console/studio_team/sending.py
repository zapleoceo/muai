"""Persist ordinary Studio submissions and recover them through the department replay path."""
from __future__ import annotations

import logging

from fastapi import HTTPException
from vera_shared.llm.subscription_route import UNAVAILABLE

from dashboard.console import studio_broker
from dashboard.console.department import role_worker
from dashboard.console.department import sending as department
from dashboard.console.studio_team import engine
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)


def hold(seen: st.Row, ticket: str, retry: st.Row | None) -> studio_broker.Hold:
    async def save(request: st.Row, target: st.Row) -> None:
        async with st.atomic():
            await engine._recheck_run(seen["id"])
            row = await st.require("run", seen["id"])
            await st.put("run", row["id"], {**row, "submission": {
                "request": request, "target": target, "ticket": ticket,
                "sent_at": st.clock(), "model_retry": retry,
            }})
    return save


async def _accepted(row: st.Row, call: st.Row, job: int) -> None:
    await engine.accept(call["ticket"], job)
    if await engine.transition(row, "running", "Задание принято Брокером", job=job,
                               submission=None, model_retry=call["model_retry"]) is None:
        await engine.cancel_quietly(job)


async def recover(row: st.Row) -> None:
    call = row.get("submission")
    if not call:
        await engine.transition(row, "failed", "Нет сохранённого запроса. Проверьте запуск у Брокера")
        return
    await engine._recheck_run(row["id"])
    attempt = await st.find("attempt", call["ticket"])
    if attempt and attempt.get("job_id"):
        await _accepted(row, call, attempt["job_id"])
        return
    try:
        job = await department.recover_request(call)
    except studio_broker.BrokerError as exc:
        if exc.status == 409 and exc.kind != UNAVAILABLE:
            job_id = exc.existing_job_id
            if job_id is None or (await studio_broker.job(job_id)).get("trace_id") != call["ticket"]:
                raise HTTPException(409, "Ключ запроса занят. Сверьте запуск у Брокера") from exc
            await _accepted(row, call, job_id)
        elif exc.status is None or exc.status >= 500 or exc.status in department.TEMPORARY or exc.kind == UNAVAILABLE:
            log.warning("Studio recovery %s: %s", row["id"], exc)
            seconds = role_worker.quota_wait({})[1] if exc.status == 429 else department.PAUSE
            await engine.transition(row, "sending", department.UNANSWERED, due=department.after(seconds))
        else:
            raise
    else:
        await _accepted(row, call, job["job_id"])
