"""Доставка MCP Events из outbox: подпись на каждую попытку, backoff, 410/413 без повторов.

Функция `deliver_due` вызывается из существующего poll-цикла; сама ничего не запускает.
Каждая строка бронируется прямо перед своей попыткой (FOR UPDATE SKIP LOCKED, attempts+1
отдельным коммитом), запрос наружу идёт вне транзакции, итог пишется ещё одним коммитом.
"""
from __future__ import annotations

import asyncio
import logging
import os
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, select, update
from vera_shared.backoff import exp_backoff
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session
from vera_shared.db.models_room_events import (
    RoomEventOutboxRow,
    RoomEventSubscriptionRow,
)
from vera_shared.room.event_outbox import announces_message, may_notify
from vera_shared.timeutil import utc_naive_now

from vera_mcp.auth import allowed_rooms
from vera_mcp.events_net import (
    MAX_BODY_BYTES,
    CallbackRejected,
    check_callback_url,
    post_pinned,
    signed_headers,
)
from vera_mcp.room_oauth import configured_agents

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 6
BASE_DELAY_S = 5.0
MAX_DELAY_S = 900.0
MAX_CONCURRENCY = 5
# предел времени одного подписчика за проход: дольше его строки ждут следующего прохода
SUBSCRIBER_DEADLINE_S = 20.0
# итог строки, у которой последняя попытка оборвалась без ответа (падение службы)
NO_OUTCOME = "no_outcome"
# итог попытки, которую оборвало исключение внутри службы (не ответ приёмника)
INTERNAL_ERROR = "internal_error"


def backoff_delay(attempt: int, rand: Callable[[], float] = random.random) -> float:
    """Экспоненциальная задержка с потолком и джиттером 50..100%."""
    return exp_backoff(attempt, BASE_DELAY_S, cap=MAX_DELAY_S, jitter=0.5 + rand() / 2)


@dataclass(frozen=True)
class _Ready:
    """То, что нужно для запроса наружу, без открытой сессии."""
    row_id: int
    event_id: str
    body: str
    sub_id: str
    callback_url: str
    encrypted_secret: str


def _close(row: RoomEventOutboxRow, status: str, error: str | None, now: datetime) -> None:
    row.status, row.last_error = status, error
    row.delivered_at = now if status == "delivered" else None


def _reason(outcome: int | str) -> str:
    return f"http_{outcome}" if isinstance(outcome, int) else str(outcome)


async def _revoke_all(sub_id: str) -> None:
    async with get_session() as s:
        await s.execute(update(RoomEventSubscriptionRow)
                        .where(RoomEventSubscriptionRow.id == sub_id).values(status="revoked"))
        await s.execute(update(RoomEventOutboxRow)
                        .where(RoomEventOutboxRow.subscription_id == sub_id,
                               RoomEventOutboxRow.status == "pending").values(status="revoked"))


def principal_still_authorised(principal: str, room: str) -> bool:
    """Токен/актор принципала ещё существует и комната по-прежнему разрешена."""
    return principal in configured_agents(include_internal=False) and room in allowed_rooms()


async def _claim(row_id: int, at: datetime) -> bool:
    """Бронь одной строки прямо перед отправкой: attempts+1 и срок отдельным коммитом.

    Срок считается от момента брони, а не от начала прохода, с запасом на всю попытку
    (она не дольше SUBSCRIBER_DEADLINE_S): вторая копия службы строку не возьмёт, пока
    эта её отправляет. Строка, у которой попытки уже кончились, закрывается без отправки.
    """
    async with get_session() as s:
        q = (select(RoomEventOutboxRow)
             .where(RoomEventOutboxRow.id == row_id, RoomEventOutboxRow.status == "pending",
                    RoomEventOutboxRow.next_attempt_at <= at)
             .with_for_update(skip_locked=True))
        row = (await s.execute(q)).scalars().first()
        if row is None:
            return False
        if row.attempts >= MAX_ATTEMPTS:
            _close(row, "failed", NO_OUTCOME, at)
            log.warning("mcp event %s sub=%s failed: %s", row.event_id, row.subscription_id,
                        NO_OUTCOME)
            return False
        row.attempts += 1
        pause = SUBSCRIBER_DEADLINE_S + backoff_delay(row.attempts)
        row.next_attempt_at = at + timedelta(seconds=pause)
        return True


async def _prepare(row_id: int, now: datetime) -> _Ready | None:
    """Проверки до отправки; закрытая строка или чужой статус дают None."""
    async with get_session() as s:
        row = await s.get(RoomEventOutboxRow, row_id)
        if row is None or row.status != "pending":
            return None
        sub = await s.get(RoomEventSubscriptionRow, row.subscription_id)
        if sub is None or sub.status != "active" or (sub.expires_at and sub.expires_at <= now):
            _close(row, "revoked", "subscription_inactive", now)
            return None
        if len(row.body.encode()) > MAX_BODY_BYTES:
            _close(row, "dropped", "body_too_large", now)
            return None
        if not principal_still_authorised(sub.principal, sub.room):
            sub.status = "revoked"
            _close(row, "revoked", "principal_not_authorised", now)
            await s.execute(update(RoomEventOutboxRow).where(
                RoomEventOutboxRow.subscription_id == sub.id, RoomEventOutboxRow.status == "pending",
                RoomEventOutboxRow.id != row.id).values(status="revoked"))
            return None
        if not await may_notify(s, sub.principal, sub.room, row.task_id,
                                message=announces_message(row, sub.room)):
            _close(row, "dropped", "personal_card", now)
            return None
        return _Ready(row.id, row.event_id, row.body, sub.id, sub.callback_url, sub.encrypted_secret)


async def _post(ready: _Ready, addresses: list[str]) -> int | str:
    """HTTP-статус или короткий код сетевой ошибки; тела и URL в логи не попадают."""
    secret = decrypt(ready.encrypted_secret, secret=os.environ["ROOM_OAUTH_KEY"])
    headers = signed_headers(secret, ready.event_id, ready.body, ready.sub_id)
    try:
        resp = await post_pinned(ready.callback_url, addresses, content=ready.body.encode(),
                                 headers=headers)
    except httpx.TimeoutException:
        return "timeout"
    except httpx.HTTPError:
        return "network"
    return resp.status_code


async def _settle(row_id: int, outcome: int | str, now: datetime) -> None:
    """Итог попытки отдельным коммитом. Пауза до повтора считается от конца попытки."""
    async with get_session() as s:
        row = await s.get(RoomEventOutboxRow, row_id)
        if row is None or row.status != "pending":
            return
        if isinstance(outcome, int) and 200 <= outcome < 300:
            _close(row, "delivered", None, now)
        elif outcome == 413:
            _close(row, "dropped", "http_413", now)
        elif outcome == 410:
            _close(row, "revoked", "http_410", now)
        elif isinstance(outcome, str) and outcome.startswith("rejected:"):
            _close(row, "dropped", outcome.removeprefix("rejected:"), now)
        elif row.attempts >= MAX_ATTEMPTS:
            _close(row, "failed", _reason(outcome), now)
        else:
            row.last_error = _reason(outcome)
            later = max(now, utc_naive_now()) + timedelta(seconds=backoff_delay(row.attempts))
            row.next_attempt_at = later
        log.info("mcp event %s sub=%s attempt=%s outcome=%s", row.event_id, row.subscription_id,
                 row.attempts, outcome)


async def _attempt(row_id: int, now: datetime) -> None:
    """Одна засчитанная попытка: проверки, запрос вне транзакции, итог."""
    ready = await _prepare(row_id, now)
    if ready is None:
        return
    try:
        addresses = await check_callback_url(ready.callback_url)
    except CallbackRejected as exc:
        await _settle(row_id, f"rejected:{exc.reason}", now)
        return
    outcome = await _post(ready, addresses)
    await _settle(row_id, outcome, now)
    if outcome == 410:
        await _revoke_all(ready.sub_id)


async def _deliver_subscriber(row_ids: list[int], clock: Callable[[], datetime]) -> int:
    """Строки одного подписчика строго по очереди, не дольше SUBSCRIBER_DEADLINE_S.

    Срок отсчитывается с начала работы с этим подписчиком, а не с начала прохода. Каждая
    строка бронируется прямо перед своей попыткой; строки, до которых проход не дошёл,
    не тронуты. Сбой одной попытки тратит попытку только этой строки, остальные идут дальше.
    """
    loop = asyncio.get_running_loop()
    stop_at = loop.time() + SUBSCRIBER_DEADLINE_S
    spent = 0
    for row_id in row_ids:
        left = stop_at - loop.time()
        if left <= 0:
            break
        if not await _claim(row_id, clock()):
            continue
        spent += 1
        try:
            await asyncio.wait_for(_attempt(row_id, clock()), left)
        except TimeoutError:
            log.warning("mcp event delivery: subscriber exceeded %ss deadline",
                        SUBSCRIBER_DEADLINE_S)
            await _settle(row_id, "timeout", clock())
            break
        except Exception:
            log.exception("mcp event delivery: attempt failed row=%s", row_id)
            await _settle(row_id, INTERNAL_ERROR, clock())
    return spent


async def deliver_due(*, now: datetime | None = None, limit: int = 50) -> int:
    """Одна итерация: созревшие pending-строки, по одной попытке. Возвращает число засчитанных попыток.

    `limit` — порция на каждого подписчика, а не на весь проход: подписчик с длинной
    очередью не вытесняет остальных. Подписчики идут параллельно (не больше
    MAX_CONCURRENCY), строки одного — по очереди.
    """
    moment = now or utc_naive_now()
    loop = asyncio.get_running_loop()
    began = loop.time()

    def clock() -> datetime:
        return moment + timedelta(seconds=loop.time() - began)

    rank = func.row_number().over(partition_by=RoomEventOutboxRow.subscription_id,
                                  order_by=RoomEventOutboxRow.id).label("place")
    ranked = (select(RoomEventOutboxRow.id, RoomEventOutboxRow.subscription_id, rank)
              .where(RoomEventOutboxRow.status == "pending",
                     RoomEventOutboxRow.next_attempt_at <= moment)
              .subquery())
    q = (select(ranked.c.id, ranked.c.subscription_id)
         .where(ranked.c.place <= limit).order_by(ranked.c.id))
    async with get_session() as s:
        due = [(r[0], r[1]) for r in (await s.execute(q)).all()]
    per_sub: dict[str, list[int]] = {}
    for row_id, sub_id in due:
        per_sub.setdefault(sub_id, []).append(row_id)
    gate = asyncio.Semaphore(MAX_CONCURRENCY)

    async def bounded(row_ids: list[int]) -> int:
        async with gate:
            try:
                return await _deliver_subscriber(row_ids, clock)
            except Exception:
                log.exception("mcp event delivery: subscriber pass failed")
                return 0

    return sum(await asyncio.gather(*(bounded(ids) for ids in per_sub.values())))
