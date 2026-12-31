"""Кто за карточкой: понятное имя и модель из паспорта исполнителя. Только показ, одним запросом."""
from __future__ import annotations

from functools import cache

from sqlalchemy import Row, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomMessageRow as Msg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.agent_names import agent_name, model_title, shown_model
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.intake_common import office_room
from vera_shared.office.pm_estimates import pm_rows
from vera_shared.room.lease_keys import SESSION_KEY
from vera_shared.room.personal import is_personal
from vera_shared.room.task_status import BLOCKED, IN_PROGRESS

from dashboard.console.contracts import ExecutorView, QueueItem
from dashboard.console.passport_view import named_by
from dashboard.console.registrations import display_text
from dashboard.console.revision_view import enrich
from dashboard.tasks_service import TaskItem

_TAKEN = ("claimed", "handoff_accept", "rebind")


def _low(value: str | None) -> str:
    return (value or "").strip().lower()


def _continued(row: RoomTaskRow) -> bool:
    """Released but not back in the queue: whoever held it last goes on, not the name written earlier.
    Only the view changes: `responsible` also routes the card and gives rights."""
    return row.status in (BLOCKED, IN_PROGRESS) and bool(row.holder_instance or row.holder_session)


async def _asked(s: AsyncSession, rows: list[RoomTaskRow]) -> dict[tuple[str, str], str]:
    """Кого просили выпустить отпущенную карточку. Просьба старше последнего взятия уже не в счёт."""
    keys = {(row.room, row.task_id) for row in rows if row.status == BLOCKED}
    if not keys:
        return {}
    rooms, tasks = {room for room, _ in keys}, {task for _, task in keys}
    taken = {(room, task): at for room, task, at in await s.execute(
        select(Event.room, Event.task_id, func.max(Event.at))
        .where(Event.room.in_(rooms), Event.task_id.in_(tasks), Event.kind.in_(_TAKEN))
        .group_by(Event.room, Event.task_id))}
    query = (select(Msg.room, Msg.task_id, Msg.to_agent, Msg.created_at)
             .where(Msg.room.in_(rooms), Msg.task_id.in_(tasks), Msg.to_agent.is_not(None),
                    Msg.message_id.like("office-release:%")).order_by(Msg.id))
    return {(room, task): to for room, task, to, at in await s.execute(query)
            if (room, task) in keys and ((room, task) not in taken or at >= taken[room, task])}


def _view(entry: Row) -> ExecutorView:
    declared, computer = named_by(entry.model, entry.hardware)
    model = shown_model(declared, display_text(entry.stated))
    return ExecutorView(name=agent_name(entry.principal, entry.session, display_text(entry.label), display_text(computer),
                                        display_text(entry.machine)),
                        model=model_title(model) if model else None)


async def _launched(s: AsyncSession, rows: list[RoomTaskRow]) -> dict[tuple[str, str], str]:
    """Модель, с которой серверный прогон запущен под нынешней арендой: PM мог выбрать не ту, что в паспорте."""
    fences = {(row.room, row.task_id): row.fencing_token for row in rows if row.lease_holder.startswith(BROKER_PREFIX)}
    if not fences:
        return {}
    model = Event.data[("broker_run", "model", "launched")].as_string()
    query = (select(Event.room, Event.task_id, Event.fencing_token, model)
             .where(Event.room.in_({room for room, _ in fences}), Event.task_id.in_({task for _, task in fences}),
                    Event.kind == "progress", model.is_not(None)).order_by(Event.id))
    return {(room, task): model_title(name) for room, task, fence, name in await s.execute(query)
            if fences.get((room, task)) == fence and display_text(name)}


async def _pm_reasons(s: AsyncSession, raws: list[TaskItem]) -> dict[tuple[str, str], str]:
    eligible = {(row.room, row.task_id): row for item in raws for row in (item.row,)
                if row.room == office_room() and row.responsible and not is_personal(row)}
    return {key: reason for key, body in (await pm_rows(s, eligible.values())).items()
            if body.get("responsible") == eligible[key].responsible
            and isinstance(body.get("executor_reason"), str) and (reason := display_text(body["executor_reason"]))}


async def with_passports(items: list[QueueItem], raws: list[TaskItem]) -> list[QueueItem]:
    """Держатель находится по экземпляру, иначе по агенту и сессии. Ответственный записан только именем:
    если его носят разные агенты, паспорт не выбираем."""
    await enrich(items, raws)
    held = [raw.row for item, raw in zip(items, raws, strict=True) if item.holder]
    continues = {(row.room, row.task_id) for item, raw in zip(items, raws, strict=True)
                 for row in (raw.row,) if not item.holder and _continued(row)}
    idents = {row.holder_instance for row in held if row.holder_instance}
    idents |= {raw.row.holder_instance for raw in raws
               if raw.row.holder_instance and (raw.row.room, raw.row.task_id) in continues}
    names = {_low(row.holder_session or row.lease_holder) for row in held} | {_low(raw.row.responsible) for raw in raws}
    names.discard("")
    unheld = [raw.row for item, raw in zip(items, raws, strict=True) if not item.holder]
    if not idents and not names and not any(row.status == BLOCKED for row in unheld):
        return items
    session = Instance.client_info[SESSION_KEY].as_string()
    query = (select(Instance.instance_id, Instance.principal, Instance.label, session.label("session"),
                    Instance.client_info["executor_model"].as_string().label("stated"),
                    Reg.model, Reg.hardware, Reg.machine)
             .outerjoin(Reg, (Reg.executor_id == Instance.instance_id) & (Reg.epoch == Instance.epoch)
                        & (Reg.principal == Instance.principal))
             .where(or_(Instance.instance_id.in_(idents), func.lower(session).in_(names),
                        and_(session.is_(None), func.lower(Instance.principal).in_(names))))
             .order_by(Instance.last_seen_at))
    # Под одной учёткой сотни прошлых входов, а карточек десяток: имя собирается только для входа, который показан.
    entries: dict[str, Row] = {}
    named: dict[str, dict[str, Row]] = {}
    async with get_session() as s:
        for entry in await s.execute(query):
            entries[entry.instance_id] = entry
            named.setdefault(_low(entry.session or entry.principal), {})[entry.principal] = entry  # последний вход важнее
        launched = await _launched(s, held)
        reasons = await _pm_reasons(s, raws)
        asked = await _asked(s, unheld)

    @cache
    def shown(ident: str) -> ExecutorView:
        return _view(entries[ident])

    for item, raw in zip(items, raws, strict=True):
        row, sessions = raw.row, named.get(_low(raw.row.responsible), {})
        item.assignment_reason = reasons.get((row.room, row.task_id))
        item.assignee = shown(next(iter(sessions.values())).instance_id) if row.responsible and len(sessions) == 1 else None
        if (row.room, row.task_id) in continues:
            entry = entries.get(row.holder_instance or "")
            last = row.holder_session or (entry and (entry.session or entry.principal))
            if name := display_text(last):
                item.responsible, item.assignee = name, shown(entry.instance_id) if entry else None
        if not item.holder and (next_one := display_text(asked.get((row.room, row.task_id)))):
            item.responsible, item.assignee = next_one, None
        if item.holder:
            entry = (entries.get(row.holder_instance or "")
                     or named.get(_low(row.holder_session or row.lease_holder), {}).get(row.lease_holder))
            view = shown(entry.instance_id) if entry else None
            if model := launched.get((row.room, row.task_id)):
                view = (view or ExecutorView(name=agent_name(row.lease_holder))).model_copy(update={"model": model})
            item.holder.passport = view
    return items
