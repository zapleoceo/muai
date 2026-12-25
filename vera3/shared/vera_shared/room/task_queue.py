"""Очередь задач комнаты: список с вниманием и атомарный подбор следующей задачи."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal

from sqlalchemy import String, and_, cast, exists, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_office import RoomTaskOriginRow
from vera_shared.db.models_room import RoomMessageRow, RoomTaskQuestionRow, RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.office import fitness, pm_models
from vera_shared.office.batch_claims import BATCH, WAIT_LEASE, held_batch
from vera_shared.office.batch_delivery import BatchDelivery, Fits
from vera_shared.office.batch_queue import BatchQueue
from vera_shared.office.batch_quota import REASONS, Gate
from vera_shared.office.batches import Card, batch_mode
from vera_shared.office.executors.broker_reservations import take_turn
from vera_shared.office.self_pickup import in_self_pickup, is_self_pickup
from vera_shared.room.claim_gate import answered_questions, check_new_lease
from vera_shared.room.lease_instances import LeaseIdentity, resolve_instance
from vera_shared.room.owner_block import answer_requeued
from vera_shared.room.personal import agent_aliases, is_personal, private_recipient
from vera_shared.room.privacy import visible
from vera_shared.room.review_guard import review_condition, under_review
from vera_shared.room.task_attention import tasks_with_attention
from vera_shared.room.task_events import record_event
from vera_shared.room.task_fields import ASSIGNED
from vera_shared.room.task_lease import require_instance_if_canary
from vera_shared.room.task_view import task_dict
from vera_shared.room.tasks import _unconfirmed_voice, apply_claim
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.attest_state import attestation_for

Queue = Literal["open", "unclaimed"]
CANDIDATES = 50
WHOLE_QUEUE = 1000  # batches need every card at once


def _no_live_lease(now: Any) -> Any:
    return or_(RoomTaskRow.lease_holder.is_(None), RoomTaskRow.lease_until.is_(None),
               RoomTaskRow.lease_until <= now)


def _not_waiting(now: Any) -> Any:
    return or_(RoomTaskRow.waiting_until.is_(None), RoomTaskRow.waiting_until <= now)


FINAL_STATUSES = ("done", "cancelled")


def _unresolved_question() -> Any:
    """Вопрос в open (ждёт владельца) или answered (ждёт ack): такую задачу `next` не берёт.
    Исключение — карточка, которую в очередь вернул сам ответ владельца."""
    def has(status: str) -> Any:
        return exists().where(RoomTaskQuestionRow.room == RoomTaskRow.room,
                              RoomTaskQuestionRow.task_id == RoomTaskRow.task_id,
                              RoomTaskQuestionRow.status == status)
    return or_(has("open"), and_(has("answered"),
                                 ~answer_requeued(RoomTaskRow.room, RoomTaskRow.task_id)))


async def list_tasks(*, room: str, status: str | None, limit: int,
                     queue: Queue | None = None) -> list[dict[str, Any]]:
    """queue=open — все незавершённые; queue=unclaimed — незавершённые без живой аренды и без ожидания."""
    now = utc_naive_now()
    q = select(RoomTaskRow).where(RoomTaskRow.room == room, visible(RoomTaskRow.room, RoomTaskRow.task_id))
    if status is not None:
        q = q.where(RoomTaskRow.status == status)
    if queue is not None:
        q = q.where(RoomTaskRow.status.notin_(FINAL_STATUSES))
    if queue == "unclaimed":
        q = q.where(_no_live_lease(now), _not_waiting(now))
    async with get_session() as s:
        rows = (await s.execute(q.order_by(RoomTaskRow.updated_at.desc()).limit(limit))
                ).scalars().all()
        return await tasks_with_attention(s, list(rows), now)


async def held_by(*, room: str, agent: str, limit: int = 50) -> list[dict[str, Any]]:
    """Незавершённые задачи, где agent записан держателем (в т.ч. с истёкшей арендой
    и под прежним именем `hub/<agent>`)."""
    q = select(RoomTaskRow).where(RoomTaskRow.room == room,
                                  RoomTaskRow.lease_holder.in_(agent_aliases(agent)),
                                  RoomTaskRow.status.notin_(FINAL_STATUSES),
                                  visible(RoomTaskRow.room, RoomTaskRow.task_id)).limit(limit)
    async with get_session() as s:
        rows = (await s.execute(q)).scalars().all()
        return await tasks_with_attention(s, list(rows), utc_naive_now())


async def _deps_done(s: AsyncSession, row: RoomTaskRow) -> bool:
    deps = set(row.depends_on or [])
    if not deps:
        return True
    done = (await s.execute(select(RoomTaskRow.task_id).where(
        RoomTaskRow.room == row.room, RoomTaskRow.task_id.in_(deps),
        RoomTaskRow.status == "done"))).scalars().all()
    return len(set(done)) == len(deps)


async def _still_eligible(s: AsyncSession, row: RoomTaskRow, now: Any, agent: str, *,
                          broker_offer: bool = False, named: bool = False) -> bool:
    """named: карточка назначена этой сессии, и ручная выдача её от неё не прячет."""
    if await attestation_for(s, row.room, row.task_id):
        return False
    if _unconfirmed_voice(row.refs):
        return False
    if (row.status != "open" or not (row.auto_pickup or named)
            or (row.lease_holder and row.lease_until and row.lease_until > now)):
        return False
    if (row.pending_handoff_to or (row.waiting_until and row.waiting_until > now)
            or await under_review(s, row)):
        return False
    if not await _deps_done(s, row):
        return False
    # ворота §3 под блокировкой: recovery_hold, паузы, вопрос, ответ без ack, ожидание владельца
    return await check_new_lease(s, row, now, agent=agent, via="next",
                                 broker_offer=broker_offer) is None


async def _own_label(s: AsyncSession, identity: LeaseIdentity | None,
                     session: str | None) -> str | None:
    """Имя сессии: из проверенной регистрации, а без неё из запроса."""
    registered = await s.get(RoomLeaseInstanceRow, identity.instance_id) if identity else None
    if registered is None:
        return session
    return (registered.client_info or {}).get("session") or registered.label or session


def _named_for(row: RoomTaskRow, label: str | None) -> bool:
    """Самоподбор: карточка с ответственным без автоподбора видна ему в его же очереди."""
    return bool(label and row.responsible == label and row.waiting_reason in (None, "", ASSIGNED)
                and is_self_pickup(row.project))


def _takeable(label: str | None) -> Any:
    automatic = RoomTaskRow.auto_pickup.is_(True)
    if not label:
        return automatic
    return or_(automatic, and_(
        RoomTaskRow.responsible == label, in_self_pickup(RoomTaskRow.project),
        func.coalesce(RoomTaskRow.waiting_reason, "").in_(("", ASSIGNED))))


async def _addressed_elsewhere(s: AsyncSession, row: RoomTaskRow, now: Any,
                               identity: LeaseIdentity | None, *, named: bool) -> bool:
    if named:
        return False
    if await pm_models.owner_assigned(s, row):
        return True
    # при самоподборе адресный запрос никого не держит: карточку берёт первый подходящий
    return not is_self_pickup(row.project) and await _delivery_reserved(s, row, now, identity)


async def _delivery_reserved(s, row, now, identity) -> bool:
    if not row.responsible:
        return False
    body = ConsoleStudioItemRow.body
    reserved = await s.scalar(select(body).where(
        ConsoleStudioItemRow.kind == "inbox_delivery",
        body["room"].as_string() == row.room, body["task"].as_string() == row.task_id,
        body["state"].as_string() == "sent", body["target"].as_string() == row.responsible,
        body["deadline"].as_string() > now.isoformat(timespec="microseconds"),
    ).order_by(body["deadline"].as_string().desc()).limit(1))
    if not reserved:
        return False
    registered = await s.get(RoomLeaseInstanceRow, identity.instance_id) if identity else None
    if not registered or row.responsible not in ((registered.client_info or {}).get("session"), registered.principal):
        return True  # A request to a whole account is open to each of its sessions that suits the card.
    recipient = reserved.get("recipient")
    if not recipient:
        key = sha256(row.task_id.encode()).hexdigest()
        recipient = await s.scalar(select(RoomMessageRow.to_agent).where(
            RoomMessageRow.room == row.room, RoomMessageRow.task_id == row.task_id,
            RoomMessageRow.from_agent == "office_dashboard", RoomMessageRow.status == "request",
            RoomMessageRow.message_id == f"inbox-issue-{key}-{reserved.get('attempt', 0)}",
        ).limit(1))
    return registered.principal != recipient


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


@dataclass(frozen=True)
class Picker:
    """One caller's queue: which cards may be asked for, their order, and every check of one card with its lease."""
    query: Any
    batches: BatchQueue
    delivery: BatchDelivery | None
    quota: Gate
    ready: Callable[[AsyncSession, RoomTaskRow], Awaitable[bool]]
    take: Callable[..., Awaitable[dict[str, Any] | None]]

    async def prepare(self, s: AsyncSession) -> None:
        """The plan inside the caller's transaction, for a first card that did not come from the queue."""
        ids = await s.scalars(self.query.order_by(
            RoomTaskRow.priority, RoomTaskRow.created_at, RoomTaskRow.task_id).limit(WHOLE_QUEUE))
        await self.batches.prepare(s, list(ids), self.ready)


async def picker(s: AsyncSession, *, room: str, agent: str, first: LeaseIdentity | None, project: str | None = None,
                 session: str | None = None, account: str | None = None, lease_seconds: int = 0,
                 skip_ref_prefix: str | None = None, required_ref: str | None = None,
                 created_by: str | None = None, skip_origin: tuple[str, str] | None = None,
                 skip_office_intake: bool = False, visit=None, probe_only: bool = False, relay: bool = False,
                 batch: int | None = None, via: str = "next", spoken: Collection[str] = (),
                 joined: Collection[str] = ()) -> Picker:
    """The one set of rules for `next_task` and for the companions of an offer (`office.dispatch.offer_batches`)."""
    label = await _own_label(s, first, session)
    q = (select(RoomTaskRow.task_id).where(
        RoomTaskRow.room == room, RoomTaskRow.status == "open",
        _takeable(label), _no_live_lease(utc_naive_now()),
        RoomTaskRow.recovery_hold.is_(False), ~_unresolved_question(), ~review_condition(),
        RoomTaskRow.pending_handoff_to.is_(None),
        _not_waiting(utc_naive_now()))
    )
    if project is not None:
        q = q.where(RoomTaskRow.project == project)
    if skip_office_intake:
        q = q.where(~exists().where(RoomTaskOriginRow.room == RoomTaskRow.room,
                                    RoomTaskOriginRow.task_id == RoomTaskRow.task_id))
    if created_by is not None:
        q = q.where(RoomTaskRow.created_by == created_by)
    if skip_origin:
        creator, prefix = skip_origin
        q = q.where(or_(RoomTaskRow.created_by != creator,
                        ~RoomTaskRow.task_id.startswith(prefix, autoescape=True)))
    if skip_ref_prefix:
        # в SQL, иначе первые CANDIDATES уже обработанных задач прячут новые;
        # грубый LIKE по тексту refs, точная проверка префикса — ниже под блокировкой
        q = q.where(~cast(RoomTaskRow.refs, String).contains(skip_ref_prefix))
    if required_ref:
        q = q.where(cast(RoomTaskRow.refs, String).contains(required_ref))
    # a relay does not do the work, but it becomes the holder; a probe takes nothing, shadow has nothing to log
    mode = batch_mode()
    quiet = probe_only and mode == "shadow"
    batches = BatchQueue(room=room, agent=agent, instance_id=first.instance_id if first else None,
                         session=session, mode="off" if relay or quiet else mode, barrier="off" if quiet else mode)

    delivery = (BatchDelivery(batches, batch, room=room, instance_id=first.instance_id, spoken=spoken, joined=joined)
                if batch and first and not probe_only and batches.mode == "on" else None)

    quota = Gate(first.instance_id if first else None)

    async def ready(s: AsyncSession, row: RoomTaskRow) -> bool:
        return await _still_eligible(s, row, utc_naive_now(), agent, named=_named_for(row, label))

    async def take(s: AsyncSession, task_id: str, identity: LeaseIdentity | None, seconds: int = lease_seconds,
                   fits: Fits | None = None, *, peek: bool = False) -> dict[str, Any] | None:
        """Every check of one card and its lease. None: this caller does not get the card now.
        peek: the checks alone, without a lock that would hide the card from a real request."""
        if not (probe_only or peek):
            await batches.enter(s)  # the caller has entered first of all, this only keeps the rule with the lease
        card = select(RoomTaskRow).where(RoomTaskRow.room == room, RoomTaskRow.task_id == task_id)
        row = (await s.execute(
            (card if peek else card.with_for_update(skip_locked=True))
            .execution_options(populate_existing=True))).scalar_one_or_none()
        now = utc_naive_now()  # после блокировки: ожидание могло занять время
        named = row is not None and _named_for(row, label)
        if row is None or not await _still_eligible(s, row, now, agent, named=named):
            if visit:
                visit.reasons.add("ограничения задачи или незавершённые зависимости")
            return None
        if project is not None and row.project != project:
            return None
        if skip_office_intake and await s.get(RoomTaskOriginRow, (room, task_id)):
            return None
        if skip_ref_prefix and any(str(r.get("ref", "")).startswith(skip_ref_prefix)
                                   for r in row.refs or []):
            return None
        if created_by is not None and row.created_by != created_by:
            return None
        if skip_origin and row.created_by == skip_origin[0] and task_id.startswith(skip_origin[1]):
            return None
        if required_ref and not any(
                r.get("ref") == required_ref
                for r in row.refs or []):
            return None
        if await _addressed_elsewhere(s, row, now, identity, named=named):
            if visit:
                visit.reasons.add("адресные назначения")
            return None
        if (named and is_personal(row)
                and not private_recipient(agent, label)
                or await pm_models.refusal(s, row, now, agent, session, identity)):
            if visit:
                visit.reasons.add("требования к сессии и доступу")
            return None
        if not relay and (lacking := await fitness.withheld(
                s, row, identity.instance_id if identity else None)):
            if visit:
                visit.reasons.add(f"требования карточек, которых нет в паспорте сессии ({lacking.names})")
            return None
        if fits and not fits(Card.of(row)) or not await batches.allows(s, row):
            return None
        # a companion fits into what was counted for the first card, a relay does not do the work
        if fits is None and not relay and not await quota.opens(s, (room, task_id)):
            return None
        if probe_only or peek:
            return {"available": True}
        answered = await answered_questions(s, row)
        apply_claim(row, agent=agent, now=now, lease_seconds=seconds,
                    session=session, account=account, identity=identity)
        await record_event(s, room=room, task_id=task_id, kind="claimed", agent=agent,
                           session=session, account=account,
                           fencing_token=row.fencing_token,
                           data={"via": via, **({"instance_id": identity.instance_id} if identity else {}),
                                 **({BATCH: delivery.id} if delivery else {}),
                                 **({"answered_qids": [a["qid"] for a in answered]} if answered else {})})
        await s.refresh(row)
        return {**task_dict(row), **({"answered_questions": answered} if answered else {})}

    return Picker(q, batches, delivery, quota, ready, take)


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
