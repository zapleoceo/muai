"""Опрос джобы AIbroker (`/v1/jobs/{id}`) до терминального состояния или дедлайна."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from vera_shared.llm.broker_errors import (
    BrokerCallFailed,
    BrokerJobCancelled,
    BrokerJobErrored,
    BrokerJobGone,
    BrokerJobPending,
    _short,
)

# Имя прежнего модуля: опрос жил в broker_client, фильтры журнала завязаны на него.
log = logging.getLogger("vera_shared.llm.broker_client")

#: Ответы на ОПРОС, после которых джоба у брокера, скорее всего, жива: прокси
#: или сам API на мгновение недоступен. 429 — тоже «подожди», не «упало».
_POLL_TRANSIENT = frozenset({429, 500, 502, 503, 504})
LONG_POLL_S = 10.0  # столько Брокер держит запрос открытым; ответ приходит сразу, как джоба готова
LONG_POLL_RETRY_S = 2.0  # пауза между длинными опросами, в том числе после 429 (Retry-After: 2)
# Срочный опрос после сбоя: первая пауза, дальше вдвое до LONG_POLL_RETRY_S. Ровные 0,25 с
# при лежащем Брокере давали четыре запроса в секунду на каждый ожидающий ответ.
INTERACTIVE_RETRY_S = 0.25


async def poll_job(c: httpx.AsyncClient, base_url: str, job_id: int | str, *,
                   ceiling: float, poll_after_s: float, interactive: bool = False,
                   long_poll: bool = False) -> dict[str, Any]:
    """Тело ответа джобы в статусе `done`; иначе — исключение.

    Сбой самого ОПРОСА (сеть, 5xx прокси) — не сбой джобы: брокер её считает
    дальше. До 13.09.2026 один 502 от Cloudflare на GET бросал ожидание, id
    джобы терялся, и следующая попытка отправляла фото заново — двойной счёт
    модели. Теперь такой ответ = «ещё не знаю», опрос продолжается до
    дедлайна, а по дедлайну уходит BrokerJobPending с id — как у обычной
    долгой джобы.

    `long_poll` — ждать готовности внутри запроса (`?wait=`), а не спать между опросами.
    `interactive` — то же для ответа владельцу: после сбоя первый повтор почти сразу, каждый следующий
    сбой подряд удваивает паузу до LONG_POLL_RETRY_S (вместе с `long_poll` — обычная пауза).
    """
    deadline = time.monotonic() + ceiling
    url = f"{base_url}/v1/jobs/{job_id}"
    waits = long_poll or interactive
    urgent = interactive and not long_poll
    backoff = INTERACTIVE_RETRY_S
    if waits:
        poll_after_s = 0
    while True:
        if waits and time.monotonic() + poll_after_s >= deadline:
            raise BrokerJobPending(job_id, ceiling)
        await asyncio.sleep(poll_after_s)
        try:
            if waits:
                # Пауза на случай сбоя этого опроса; ответ «pending» задаёт свою.
                poll_after_s = backoff if urgent else LONG_POLL_RETRY_S
                backoff = min(backoff * 2, LONG_POLL_RETRY_S)
                remaining = deadline - time.monotonic()
                async with asyncio.timeout(remaining):
                    r = await c.get(url, params={"wait": min(LONG_POLL_S, max(0, remaining))})
            else:
                r = await c.get(url)
        except Exception as e:  # noqa: BLE001 — a poll failure never resubmits the model job
            log.warning("job %s poll network error (%s) — keep polling", job_id, e)
            r = None
        if r is not None and r.status_code == 404:
            raise BrokerJobGone(job_id)
        if r is None or r.status_code in _POLL_TRANSIENT:
            if r is not None:
                log.warning("job %s poll %s — keep polling", job_id, r.status_code)
            if time.monotonic() > deadline:
                raise BrokerJobPending(job_id, ceiling)
            continue
        if r.status_code >= 400:
            raise BrokerCallFailed(f"broker poll {r.status_code}: {_short(r.text)}", r.status_code)

        data = r.json()
        status = data.get("status")
        if status == "pending":
            if time.monotonic() > deadline:
                raise BrokerJobPending(job_id, ceiling)
            backoff = INTERACTIVE_RETRY_S  # Брокер ответил: следующий сбой — снова с короткой паузы
            poll_after_s = LONG_POLL_RETRY_S if long_poll else float(data.get("poll_after_s") or poll_after_s)
            continue
        if status == "error":
            raise BrokerJobErrored(job_id, data.get("error"), data.get("error_code"))
        if status == "cancelled":
            raise BrokerJobCancelled(job_id)
        if status != "done":
            # Malformed/unexpected response (bad JSON, new status we don't
            # know about) must NOT be treated as a silent success with an
            # empty answer — that's worse than a clear error.
            raise BrokerCallFailed(f"job {job_id} unexpected status: {status!r}")
        return data
