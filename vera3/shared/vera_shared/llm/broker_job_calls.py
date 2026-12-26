"""Задание AIbroker для ответа чата: постановка в /v1/jobs с повтором и опрос до ответа.

Сам цикл опроса — `broker_jobs.poll_job`; здесь — отправка и учёт расхода ответа.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from vera_shared.llm import broker_conn
from vera_shared.llm.broker_errors import NETWORK, BrokerCallFailed
from vera_shared.llm.broker_jobs import poll_job
from vera_shared.llm.broker_post import _post
from vera_shared.llm.broker_usage import _chat_meta, _log_usage
from vera_shared.llm.queue_route import is_queue_absent, mark_absent, queue_usable
from vera_shared.llm.usage_receipts import usage_fields, usage_meter

# Имя прежнего модуля: отправка жила в broker_client, фильтры журнала завязаны на него.
log = logging.getLogger("vera_shared.llm.broker_client")

# Столько раз отправка задания повторяется после обрыва связи; правила — `_send_job`.
SUBMIT_RETRIES = 1
SUBMIT_RETRY_PAUSE_S = 0.5


async def _send_job(c: httpx.AsyncClient, params: dict[str, str], payload: dict[str, Any],
                    key: str | None, *, derive_on_conflict: bool = False) -> dict[str, Any]:
    """POST /v1/jobs. Обрыв связи — тот же запрос ещё раз, не больше SUBMIT_RETRIES.

    С ключом повтор всегда вернёт то же задание. Без ключа Брокер вернёт его, пока оно не завершено;
    если задание успело закончиться за паузу SUBMIT_RETRY_PAUSE_S, повтор создаст второе.
    Поэтому ReadTimeout без ключа не повторяется: за срок чтения задание, скорее всего, уже посчитано.

    После повтора 409 не значит «ключ занят другим запросом»: задание могло быть принято
    первой попыткой, поэтому производный ключ тогда не берётся — отказ уходит вызывающему.
    """
    retries = 0
    while True:
        try:
            return await _post(c, "/v1/jobs", params, payload, idempotency_key=key)
        except BrokerCallFailed as e:
            repeatable = e.code == NETWORK and (key or not isinstance(e.__cause__, httpx.ReadTimeout))
            if repeatable and retries < SUBMIT_RETRIES:
                retries += 1
                log.info("job submit connection lost (%s) — repeating the same request", type(e.__cause__).__name__)
                await asyncio.sleep(SUBMIT_RETRY_PAUSE_S)
                continue
            if not (key and derive_on_conflict and e.status == 409 and not retries):
                raise
            break
    # The prompt or the route changed since the first submit, so its job is not the answer to this request.
    log.info("idempotency key already used for another payload — submitting under a derived key")
    return await _send_job(c, params, payload, f"{key}.changed")


async def _submit_job(c: httpx.AsyncClient, capability: str, queue: str | None,
                      payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
    async def post(params: dict[str, str]) -> dict[str, Any]:
        return await _send_job(c, params, payload, idempotency_key, derive_on_conflict=True)

    if queue and queue_usable(queue):
        try:
            return await post({"queue": queue})
        except BrokerCallFailed as e:
            if not is_queue_absent(e.status, str(e), e.refusal):
                raise
            mark_absent(queue)
            log.info("queue %s absent on broker (HTTP %s) — falling back to %s", queue,
                     e.status, capability)
    return await post({"capability": capability})


async def _poll_job(c: httpx.AsyncClient, job_id: int | str, *, ceiling: float,
                    poll_after_s: float, workflow: str | None, event_id: int | None,
                    capability: str, interactive: bool = False, agent: str | None = None,
                    long_poll: bool = False) -> tuple[str, dict[str, Any]]:
    data = await poll_job(c, broker_conn.BROKER_URL, job_id, ceiling=ceiling, poll_after_s=poll_after_s,
                          interactive=interactive, long_poll=long_poll)
    meta = _chat_meta(data)
    receipt = f"job:{job_id}" if type(job_id) is int and 0 < job_id < 2**63 else None
    await _log_usage({**meta, "meter": usage_meter(data, agent=agent), "receipt_key": receipt,
                      "latency_ms": usage_fields(data)["latency_ms"]},
                     workflow, event_id, capability)
    return data.get("text", ""), meta
