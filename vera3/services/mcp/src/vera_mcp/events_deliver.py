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
from sqlalchemy.ext.asyncio import AsyncSession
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
NOT_AUTHORISED = "principal_not_authorised"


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


async def _revoke_others(s: AsyncSession, row: RoomEventOutboxRow) -> None:
    """Отзыв подписки строки и её прочих pending в той же транзакции, что и итог строки."""
    await s.execute(update(RoomEventSubscriptionRow)
                    .where(RoomEventSubscriptionRow.id == row.subscription_id)
                    .values(status="revoked"))
    await s.execute(update(RoomEventOutboxRow).where(
        RoomEventOutboxRow.subscription_id == row.subscription_id,
        RoomEventOutboxRow.status == "pending", RoomEventOutboxRow.id != row.id)
        .values(status="revoked"))


async def _lock_subscription(s: AsyncSession, row_id: int) -> None:
    """Замки для отзыва: сначала подписка, как у отписки, потом её pending по возрастанию id.

    Кто держит только свою строку, подписку не ждёт, поэтому взаимной блокировки нет."""
    sub_id = await s.scalar(select(RoomEventOutboxRow.subscription_id).where(RoomEventOutboxRow.id == row_id))
    await s.execute(select(RoomEventSubscriptionRow.id).where(RoomEventSubscriptionRow.id == sub_id)
                    .with_for_update(key_share=True))
    await s.execute(select(RoomEventOutboxRow.id).where(
        RoomEventOutboxRow.subscription_id == sub_id, RoomEventOutboxRow.status == "pending")
        .order_by(RoomEventOutboxRow.id).with_for_update())


async def _held(s: AsyncSession, row_id: int, attempt: int, *,
                revokes: bool = False) -> RoomEventOutboxRow | None:
    """Строка под замком, если она ещё pending и бронь этой попытки никто не перехватил.

    Бронь могла истечь, пока попытка шла, и строку взяла новая попытка (attempts вырос):
    тогда старая попытка строку не трогает. Замок держится до коммита итога, поэтому
    проверка номера и запись итога атомарны относительно чужого `_claim`.
    `revokes` — итог отзовёт подписку: её замки берутся раньше, а строка проверяется уже под ними.
    """
    if revokes:
        await _lock_subscription(s, row_id)
    q = (select(RoomEventOutboxRow)
         .where(RoomEventOutboxRow.id == row_id, RoomEventOutboxRow.status == "pending",
                RoomEventOutboxRow.attempts == attempt)
         .with_for_update())
    return (await s.execute(q)).scalars().first()


def principal_still_authorised(principal: str, room: str) -> bool:
    """Токен/актор принципала ещё существует и комната по-прежнему разрешена."""
    return principal in configured_agents(include_internal=False) and room in allowed_rooms()


async def _claim(row_id: int, at: datetime) -> int | None:
    """Бронь одной строки прямо перед отправкой: attempts+1 и срок отдельным коммитом.

    Срок считается от момента брони, а не от начала прохода, с запасом на всю попытку
    (она не дольше SUBSCRIBER_DEADLINE_S): вторая копия службы строку не возьмёт, пока
    эта её отправляет. Строка, у которой попытки уже кончились, закрывается без отправки.
    Возвращает номер забронированной попытки: по нему `_prepare` и `_settle` отличают
    свою бронь от более поздней.
    """
    async with get_session() as s:
        q = (select(RoomEventOutboxRow)
             .where(RoomEventOutboxRow.id == row_id, RoomEventOutboxRow.status == "pending",
                    RoomEventOutboxRow.next_attempt_at <= at)
             .with_for_update(skip_locked=True))
        row = (await s.execute(q)).scalars().first()
        if row is None:
            return None
        if row.attempts >= MAX_ATTEMPTS:
            _close(row, "failed", NO_OUTCOME, at)
            log.warning("mcp event %s sub=%s failed: %s", row.event_id, row.subscription_id,
                        NO_OUTCOME)
            return None
        row.attempts += 1
        pause = SUBSCRIBER_DEADLINE_S + backoff_delay(row.attempts)
        row.next_attempt_at = at + timedelta(seconds=pause)
        return row.attempts


async def _prepare(row_id: int, attempt: int, now: datetime) -> _Ready | None:
    """Проверки до отправки; закрытая строка, чужой статус или чужая бронь дают None."""
    async with get_session() as s:
        row = await _held(s, row_id, attempt)
        if row is None:
            return None
        sub = await s.get(RoomEventSubscriptionRow, row.subscription_id)
        if sub is None or sub.status != "active" or (sub.expires_at and sub.expires_at <= now):
            _close(row, "revoked", "subscription_inactive", now)
            return None
        if len(row.body.encode()) > MAX_BODY_BYTES:
            _close(row, "dropped", "body_too_large", now)
            return None
        if principal_still_authorised(sub.principal, sub.room):
            if not await may_notify(s, sub.principal, sub.room, row.task_id,
                                    message=announces_message(row, sub.room)):
                _close(row, "dropped", "personal_card", now)
                return None
            return _Ready(row.id, row.event_id, row.body, sub.id, sub.callback_url, sub.encrypted_secret)
    # Отзыв только после коммита: под замком своей строки ждать подписку нельзя.
    await _settle(row_id, attempt, NOT_AUTHORISED, now)
    return None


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


async def _settle(row_id: int, attempt: int, outcome: int | str, now: datetime) -> bool:
    """Итог попытки отдельным коммитом. Пауза до повтора считается от конца попытки.

    Итог пишется, только если строка ещё за этой попыткой (`_held`); запоздалый итог после
    чужой брони отбрасывается и даёт False. 410 и NOT_AUTHORISED отзывают подписку в той же транзакции.
    """
    revokes = outcome in (410, NOT_AUTHORISED)
    async with get_session() as s:
        row = await _held(s, row_id, attempt, revokes=revokes)
        if row is None:
            log.info("mcp event row=%s attempt=%s outcome=%s: stale, ignored", row_id, attempt,
                     outcome)
            return False
        if isinstance(outcome, int) and 200 <= outcome < 300:
            _close(row, "delivered", None, now)
        elif outcome == 413:
            _close(row, "dropped", "http_413", now)
        elif revokes:
            _close(row, "revoked", _reason(outcome), now)
            await _revoke_others(s, row)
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
        return True


async def _attempt(row_id: int, attempt: int, now: datetime) -> None:
    """Одна засчитанная попытка: проверки, запрос вне транзакции, итог."""
    ready = await _prepare(row_id, attempt, now)
    if ready is None:
        return
    try:
        addresses = await check_callback_url(ready.callback_url)
    except CallbackRejected as exc:
        await _settle(row_id, attempt, f"rejected:{exc.reason}", now)
        return
    outcome = await _post(ready, addresses)
    await _settle(row_id, attempt, outcome, now)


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
        if stop_at - loop.time() <= 0:
            break
        attempt = await _claim(row_id, clock())
        if attempt is None:
            continue
        spent += 1
        # Остаток считается после брони: ожидание соединения и замка в `_claim` уже
        # потрачено, и попытка не должна пережить срок подписчика (и свою бронь).
        left = stop_at - loop.time()
        try:
            await asyncio.wait_for(_attempt(row_id, attempt, clock()), left)
        except TimeoutError:
            log.warning("mcp event delivery: subscriber exceeded %ss deadline",
                        SUBSCRIBER_DEADLINE_S)
            await _settle(row_id, attempt, "timeout", clock())
            break
        except Exception:
            log.exception("mcp event delivery: attempt failed row=%s", row_id)
            await _settle(row_id, attempt, INTERNAL_ERROR, clock())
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
