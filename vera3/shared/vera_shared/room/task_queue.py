"""Очередь задач комнаты: атомарный подбор следующей задачи. Правила одной карточки — `queue_picker`."""
from __future__ import annotations

from typing import Any

from sqlalchemy import String, cast, tuple_

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office.batch_claims import BATCH, WAIT_LEASE, held_batch
from vera_shared.office.batch_quota import REASONS
from vera_shared.office.executors.broker_reservations import take_turn
from vera_shared.room.lease_check import resolve_instance
from vera_shared.room.queue_picker import WHOLE_QUEUE, picker
from vera_shared.room.task_lease import require_instance_if_canary
from vera_shared.timeutil import utc_naive_now

CANDIDATES = 50


async def _candidate_ids(query, *, sqlite, size=CANDIDATES):
    # Page in stable order. An entire page may belong to projects this instance cannot enter.
    created = RoomTaskRow.created_at
    # SQLite CURRENT_TIMESTAMP lacks fractional seconds, unlike a rebound datetime.
    order = (RoomTaskRow.priority, cast(created, String) if sqlite else created, RoomTaskRow.task_id)
    page = query.add_columns(*order[:2]).order_by(*order).limit(size)
    cursor = None
    while True:
        current = page if cursor is None else page.where(tuple_(*order) > cursor)
        async with get_session() as s:
            rows = (await s.execute(current)).all()
        for ident, priority, created in rows:
            cursor = (priority, created, ident)
            yield ident
        if len(rows) < size:
            return


async def next_task(*, room: str, agent: str, project: str | None, lease_seconds: int,
                    session: str | None, account: str | None,
                    skip_ref_prefix: str | None = None,
                    required_ref: str | None = None,
                    created_by: str | None = None,
                    skip_origin: tuple[str, str] | None = None,
                    skip_office_intake: bool = False,
                    instance: str | None = None, visit=None,
                    probe_only: bool = False, relay: bool = False,
                    batch: int | None = None, held_back: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Берёт одну подходящую задачу. Каждый кандидат блокируется FOR UPDATE SKIP LOCKED
    и перепроверяется под блокировкой: параллельный подбор не отдаст одну задачу двоим.

    relay: служба только передаёт карточку дальше и сама её не выполняет, пригодность не проверяется.
    batch: сколько смежных карточек экземпляр готов взять сразу (`office.batch_delivery`). Без визита не действует:
    повтор запроса узнаётся только по карточкам, которые экземпляр уже держит.
    held_back: сюда пишется, почему карточка есть, но подписка её не выдержит (`office.batch_quota`)."""
    async with get_session() as s:
        first = await resolve_instance(s, agent, instance)
        require_instance_if_canary(agent, first)
        pick = await picker(
            s, room=room, agent=agent, first=first, project=project, session=session, account=account,
            lease_seconds=lease_seconds, skip_ref_prefix=skip_ref_prefix, required_ref=required_ref,
            created_by=created_by, skip_origin=skip_origin, skip_office_intake=skip_office_intake,
            visit=visit, probe_only=probe_only, relay=relay, batch=batch if visit else None)
        sqlite = s.get_bind().dialect.name == "sqlite"
    batches, delivery, take = pick.batches, pick.delivery, pick.take
    async for task_id in batches.walk(_candidate_ids(
            pick.query, sqlite=sqlite, size=CANDIDATES if batches.mode == "off" else WHOLE_QUEUE), pick.ready):
        async with get_session() as s:
            if not probe_only:
                if not relay:
                    await take_turn(s)
                await batches.enter(s)
            if visit:
                identity = await visit.check(s)
                if visit.result:
                    return None
            else:
                identity = await resolve_instance(s, agent, instance)
            taken = await take(s, task_id, identity)
            if taken and delivery and identity and pick.quota.left:
                await delivery.fill(s, task_id, lambda key, fits, s=s, who=identity: take(
                    s, key, who, int(WAIT_LEASE.total_seconds()), fits), pick.quota.left)
                if row := await s.get(RoomTaskRow, (room, task_id)):
                    given = await held_batch(s, row, utc_naive_now())
                    taken[BATCH] = given and {**given, **({"limited": delivery.limited} if delivery.limited else {})}
            if taken:
                return taken
        if why := pick.quota.shut:  # the same for every other card
            if held_back is not None:
                held_back.update(limited=why, reason=f"Карточка не выдана. {REASONS[why]}.")
            return None
    if visit and batches.files_busy:
        visit.reasons.add(batches.files_busy)
    return None
