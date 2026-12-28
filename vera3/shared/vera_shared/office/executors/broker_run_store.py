"""Прогоны и паузы в базе (миграция 148): по ним новый цикл продолжает работу прежнего.

Строку прогона пишет `journal` в той же транзакции, что и след в журнале карточки. Кому принадлежит
прогон, решает аренда карточки: `take_over` переводит её на новый экземпляр под блокировкой строки
карточки, поэтому из двух циклов прогон получает один."""
from __future__ import annotations

import logging
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, delete, exists, func, null, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_broker_runs import OfficeBrokerPauseRow, OfficeBrokerRunRow
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import file_barrier
from vera_shared.office.batch_claims import BATCH, batch_id
from vera_shared.office.dispatch.offers_repo import executor_gone
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_marks import CHECKED, UNREAD_MAX_S, open_mark
from vera_shared.office.executors.broker_port import BrokerRunRequest
from vera_shared.office.executors.broker_return_kinds import Rework
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder, ModelPick
from vera_shared.office.registry.registry_repo import executor_for_update
from vera_shared.office.routing import policy_repo
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.claim_gate import FINAL_STATUSES, check_new_lease
from vera_shared.room.lease_check import resolve_instance
from vera_shared.room.task_errors import StaleLease
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import apply_claim
from vera_shared.room.task_store import _locked
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

LEASE_S = 900
QUOTA = "@quota"
_ENDED = ("settled", "refused", CHECKED)
CARD_CLOSED = "card_closed"  # карточку закончили или отменили посреди прогона
CANCEL_SENT = "cancel_sent"  # и Брокер принял отмену этого прогона
UNREADABLE = "unreadable"  # строку не прочитать: карточка возвращена, прогон сверит следующая постановка
Run = OfficeBrokerRunRow


def rework_of(raw: dict[str, Any] | None) -> Rework | None:
    return Rework(**{**raw, "remarks": tuple(raw["remarks"])}) if raw else None


def _context(run: ActiveRun) -> dict[str, Any]:
    return {"card": run.card, "rework": asdict(run.rework) if run.rework else None,
            "pick": asdict(run.pick) if run.pick else None, "provider": run.provider,
            "retaken": run.retaken, "stale": run.stale, "repo": run.repo}


async def keep_run(s: AsyncSession, who: LeaseHolder, run: ActiveRun, state: str) -> None:
    """Строка прогона рядом со следом в журнале. Карточка уже заблокирована вызывающим."""
    now = utc_naive_now()
    stored = await s.scalar(select(Run).where(Run.key == run.key).with_for_update())
    if stored is None:
        stored = Run(key=run.key, room=run.room, task_id=run.task_id, started_at=now)
        s.add(stored)
    # A replacement can reuse the key. Use the journal's author, including a recovered old request.
    stored.principal = run.submitter or who.principal
    stored.holder_instance, stored.fencing, stored.state = who.instance_id, run.fencing, state
    stored.run_id, stored.context, stored.updated_at = run.run_id or None, _context(run), now
    stored.checks, stored.unclear_since, stored.unclear_reason = 0, run.unclear_since, None
    ended = state in _ENDED
    stored.finished_at = now if ended else None
    stored.request = null() if ended or run.request is None else asdict(run.request)


async def close_left(s: AsyncSession, run: ActiveRun) -> None:
    """Перед записью следа run: другая незаконченная строка карточки. Прежний код таблицы не знал и мог
    довести прогон, не закрыв строку. Решает журнал: открыт там другой прогон или никакой — строка закрывается."""
    other = await s.scalar(select(Run.key).where(
        Run.room == run.room, Run.task_id == run.task_id, Run.finished_at.is_(None), Run.key != run.key))
    if other is None:
        return
    mark = await open_mark(s, run.room, run.task_id)
    if mark is not None and mark.data["broker_run"]["key"] == other:
        raise StaleLease(f"{run.task_id!r} already has the unfinished broker run {other}")
    await finish_run(s, other, "settled")


async def finish_run(s: AsyncSession, key: str, state: str) -> None:
    await s.execute(update(Run).where(Run.key == key).values(
        state=state, finished_at=utc_naive_now(), request=null(), context={}))


async def erase_ended() -> None:
    """Текст карточки и запрос не переживают прогон. Итог без освобождения (settled) ещё нужен новому
    циклу, поэтому его строка ждёт конца аренды. Строки законченных и отменённых карточек закрываются."""
    task = RoomTaskRow
    needed = exists().where(
        task.room == Run.room, task.task_id == Run.task_id, task.status.not_in(FINAL_STATUSES),
        or_(Run.finished_at.is_(None), and_(
            Run.state == "settled", task.lease_holder.is_not(None),
            task.holder_instance == Run.holder_instance, task.fencing_token == Run.fencing)))
    try:
        async with get_session() as s:
            await s.execute(update(Run).where(
                or_(Run.finished_at.is_(None), Run.context != {}), ~needed,
            ).values(state=case((Run.finished_at.is_(None), CARD_CLOSED), else_=Run.state),
                     finished_at=func.coalesce(Run.finished_at, utc_naive_now()), request=null(), context={},
                     ).execution_options(synchronize_session=False))
            await s.commit()
    except Exception as exc:
        log.warning("ended broker runs not erased: %s", type(exc).__name__)


async def closed_runs(principal: str) -> list[tuple[str, int]]:
    """(ключ, номер) прогонов, чью карточку закрыли, а отмену Брокер ещё не принял. Старше UNREAD_MAX_S
    не нужны: такой прогон кончился по своему сроку."""
    since = utc_naive_now() - timedelta(seconds=UNREAD_MAX_S)
    async with get_session() as s:
        rows = await s.execute(select(Run.key, Run.run_id).where(
            Run.principal == principal, Run.state == CARD_CLOSED, Run.run_id.is_not(None),
            Run.finished_at > since).order_by(Run.started_at))
        return [(row.key, row.run_id) for row in rows]


async def cancel_sent(key: str) -> None:
    async with get_session() as s:
        await s.execute(update(Run).where(Run.key == key, Run.state == CARD_CLOSED)
                        .values(state=CANCEL_SENT))
        await s.commit()


async def save_check(who: LeaseHolder, run: ActiveRun, why: str | None) -> None:
    """Неудачная сверка с Брокером; why нет — он ответил. Без записи прогон идёт дальше.
    StaleLease — прогон уже ведёт другой цикл: его строку трогать нельзя, этот цикл прогон бросает."""
    try:
        async with get_session() as s:
            mine = await s.execute(update(Run).where(
                Run.key == run.key, Run.holder_instance == who.instance_id, Run.fencing == run.fencing,
                Run.finished_at.is_(None),
            ).values(checks=run.checks, unclear_since=run.unclear_since, unclear_reason=why,
                     context=_context(run)))
            await s.commit()
    except Exception as exc:
        log.warning("check of run %s not stored: %s", run.key, type(exc).__name__)
        return
    if not mine.rowcount and await led_by_another(who, run):
        raise StaleLease(f"run {run.key} is led by another loop")


async def stored_request(s: AsyncSession, key: str) -> BrokerRunRequest | None:
    """Испорченный запрос — как потерянный: постановка сверится по записи журнала с тем же ключом."""
    raw = await s.scalar(select(Run.request).where(Run.key == key))
    try:
        return BrokerRunRequest(**raw) if raw else None
    except TypeError as exc:
        log.warning("request of run %s is not readable: %s", key, type(exc).__name__)
        return None


async def left_runs(principal: str, own: str) -> list[tuple[str, str]]:
    """(ключ, прежний экземпляр) прогонов, чью аренду держит уже пропавший экземпляр принципала."""
    task, ex, going = RoomTaskRow, OfficeExecutorRow, aliased(Run)
    async with get_session() as s:
        rows = await s.execute(select(Run.key, Run.holder_instance, ex.status, ex.last_seen_at).join(
            task, (task.room == Run.room) & (task.task_id == Run.task_id)
            & (task.fencing_token == Run.fencing) & (task.holder_instance == Run.holder_instance),
        ).outerjoin(ex, ex.executor_id == Run.holder_instance).where(
            task.lease_holder == principal, task.status.in_(("in_progress", "blocked")),
            Run.holder_instance != own, Run.state.in_(("submitting", "started", "settled")),
            # после законченного прогона под той же арендой мог быть поставлен новый: ведётся последний
            or_(Run.finished_at.is_(None), ~exists().where(
                going.room == Run.room, going.task_id == Run.task_id, or_(going.finished_at.is_(None), and_(
                    going.state == "settled", going.fencing == Run.fencing, going.started_at > Run.started_at)))),
        ).order_by(Run.started_at))
        now = utc_naive_now()
        return [(key, holder) for key, holder, status, seen in rows
                if executor_gone(status, seen, now)]


def _active(row: Run, task: RoomTaskRow) -> ActiveRun:
    """Прогон из базы: события читаются с начала, но в карточку второй раз не пишутся."""
    c = row.context
    if c.get("card") is not None and not isinstance(c["card"], dict):
        raise TypeError("card is not an object")
    age = (utc_naive_now() - row.started_at).total_seconds()
    return ActiveRun(
        row.room, row.task_id, task.fencing_token, row.run_id or 0,
        project_key_or_none(task.project) or "", row.key, repo=c.get("repo"), adopted=True,
        started=time.monotonic() - age, provider=c.get("provider"), card=c.get("card"),
        rework=rework_of(c.get("rework")), retaken=bool(c.get("retaken")),
        pick=ModelPick(**c["pick"]) if c.get("pick") else None, submitter=row.principal,
        request=BrokerRunRequest(**row.request) if row.request else None, stale=c.get("stale"),
        catch_up=True, checks=row.checks, unclear_since=row.unclear_since)


def _restored(row: Run, task: RoomTaskRow) -> ActiveRun:
    """Строку не прочитать — она закрывается, а прогон без текстов нужен, чтобы вернуть карточку."""
    try:
        return _active(row, task)
    except Exception as exc:
        log.error("run %s is not readable: %s", row.key, type(exc).__name__)
    row.state, row.finished_at, row.request, row.context = UNREADABLE, utc_naive_now(), null(), {}
    return ActiveRun(row.room, row.task_id, task.fencing_token, row.run_id or 0, key=row.key,
                     adopted=True, submitter=row.principal, unreadable=True)


async def take_over(who: LeaseHolder, key: str, previous: str) -> ActiveRun | None:
    """Аренда и прогон переходят этому экземпляру; None — их уже забрал другой цикл."""
    async with get_session() as s:
        await file_barrier.enter(s)
        ident = await resolve_instance(s, who.principal, who.instance)
        seen = await s.get(Run, key)
        if seen is None:
            return None
        task = await _locked(s, seen.room, seen.task_id)
        stored = await s.scalar(select(Run).where(Run.key == key).with_for_update()
                                .execution_options(populate_existing=True))
        now = utc_naive_now()
        if (task is None or stored is None or ident is None or stored.holder_instance != previous
                or (task.lease_holder, task.holder_instance, task.fencing_token)
                != (who.principal, previous, stored.fencing)):
            return None
        live = task.lease_until is not None and task.lease_until > now
        # срок вышел, но карточку никто не взял: обычные запреты новой аренды и занятые файлы действуют
        if not live and (await check_new_lease(
                s, task, now, agent=who.principal, via="next", broker_offer=True) is not None
                or await file_barrier.refusal(s, task, file_barrier.Taker(
                    who.principal, ident.instance_id), via="next") is not None):
            return None
        # прежний экземпляр мог снова выйти на связь, а допуск — кончиться уже после left_runs
        ex = await executor_for_update(s, previous)
        if ex is not None and not executor_gone(ex.status, ex.last_seen_at, now):
            return None
        grant = await policy_repo.current_grant(s, ACCESS_ROOM, task.project or "")
        if who.principal not in policy_repo.principals_of(grant):
            log.warning("%s: run %s not continued, no grant for the project", who.principal, key)
            return None
        fence = task.fencing_token
        outcome = apply_claim(task, agent=who.principal, now=now, lease_seconds=LEASE_S,
                              session=None, account=None, identity=ident, takeover=True)
        batch = await batch_id(s, stored.room, stored.task_id, fence)
        await record_event(
            s, room=stored.room, task_id=stored.task_id, kind="rebind", agent=who.principal,
            fencing_token=task.fencing_token,
            text=f"broker: прогон {stored.run_id or stored.key} продолжается после перезапуска",
            data={"mode": outcome, "from_instance": previous, "to_instance": ident.instance_id,
                  "epoch": ident.epoch, "from_fencing": fence, **({BATCH: batch} if batch else {})})
        # принятый офер идёт за арендой: иначе возврат карточки считался бы постоянным
        await s.execute(update(OfficeOfferRow).where(
            OfficeOfferRow.room == stored.room, OfficeOfferRow.task_id == stored.task_id,
            OfficeOfferRow.state == "accepted", OfficeOfferRow.accepted_fencing == fence,
        ).values(executor_id=ident.instance_id, accepted_fencing=task.fencing_token))
        stored.holder_instance, stored.fencing, stored.updated_at = ident.instance_id, task.fencing_token, now
        run = _restored(stored, task)
        await s.commit()
        return run


async def led_by_another(who: LeaseHolder, run: ActiveRun) -> bool:
    """Прогон ведёт другой цикл: отменять его нельзя, хотя аренда уже не наша. Строка под более ранней
    арендой — не другой цикл: карточка перешла сюда, а строку ещё не переписали."""
    async with get_session() as s:
        holder = await s.scalar(select(Run.holder_instance).where(
            Run.key == run.key, Run.finished_at.is_(None), Run.fencing > run.fencing))
    return holder is not None and holder != who.instance_id


Pauses = dict[str, tuple[datetime, int]]


async def load_pauses(principal: str, account_id: str) -> Pauses:
    p = OfficeBrokerPauseRow
    async with get_session() as s:
        rows = await s.execute(select(p.scope, p.until, p.streak).where(
            p.principal == principal, p.account_id == account_id))
        return {scope: (until.replace(tzinfo=UTC), streak) for scope, until, streak in rows}


async def save_pauses(principal: str, account_id: str, pauses: Pauses) -> None:
    """Все паузы исполнителя разом. Сбой записи прогонам не мешает: паузы остаются в памяти."""
    p = OfficeBrokerPauseRow
    try:
        async with get_session() as s:
            await s.execute(delete(p).where(p.principal == principal, p.account_id == account_id))
            s.add_all(p(principal=principal, account_id=account_id, scope=scope, streak=streak,
                        until=until.astimezone(UTC).replace(tzinfo=None))
                      for scope, (until, streak) in pauses.items())
            await s.commit()
    except Exception as exc:
        log.warning("%s: pauses not stored: %s", principal, type(exc).__name__)
