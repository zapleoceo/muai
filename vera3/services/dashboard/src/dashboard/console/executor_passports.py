"""Кто за карточкой: понятное имя, место и модель из паспорта исполнителя. Только показ, одним запросом."""
from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.agent_names import agent_parts, model_title
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.room.lease_instances import SESSION_KEY

from dashboard.console.contracts import ExecutorView, QueueItem
from dashboard.console.passport_view import passport_view
from dashboard.console.registrations import display_text
from dashboard.tasks_service import TaskItem


def _low(value: str | None) -> str:
    return (value or "").strip().lower()


def _view(principal: str, label: str | None, session: str | None, info: dict, reg: Reg | None) -> ExecutorView:
    passport = passport_view(reg)
    name = (display_text(label) or display_text(session) or "").replace("_", " ")
    model, place, own = agent_parts(name, passport.declared_model or display_text(info.get("executor_model")),
                                    display_text(passport.hardware.get("name")), display_text(reg.machine) if reg else None)
    if principal.startswith(BROKER_PREFIX) and not session:
        own = "Серверный агент"  # подпись такого исполнителя это только модель и место
    return ExecutorView(name=own or name or None, place=place or None, model=model or None)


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


async def with_passports(items: list[QueueItem], raws: list[TaskItem]) -> list[QueueItem]:
    """Держатель находится по экземпляру, иначе по агенту и сессии. Ответственный записан только именем:
    если его носят разные агенты, паспорт не выбираем."""
    held = [raw.row for item, raw in zip(items, raws, strict=True) if item.holder]
    idents = {row.holder_instance for row in held if row.holder_instance}
    names = {_low(row.holder_session or row.lease_holder) for row in held} | {_low(raw.row.responsible) for raw in raws}
    names.discard("")
    if not idents and not names:
        return items
    session = Instance.client_info[SESSION_KEY].as_string()
    query = (select(Instance.instance_id, Instance.principal, Instance.label, session, Instance.client_info, Reg)
             .outerjoin(Reg, (Reg.executor_id == Instance.instance_id) & (Reg.epoch == Instance.epoch)
                        & (Reg.principal == Instance.principal))
             .where(or_(Instance.instance_id.in_(idents), func.lower(session).in_(names),
                        and_(session.is_(None), func.lower(Instance.principal).in_(names))))
             .order_by(Instance.last_seen_at))
    exact: dict[str, ExecutorView] = {}
    named: dict[str, dict[str, ExecutorView]] = {}
    async with get_session() as s:
        for ident, principal, label, own, info, reg in await s.execute(query):
            view = exact[ident] = _view(principal, label, own, info or {}, reg)
            named.setdefault(_low(own or principal), {})[principal] = view  # последний вход важнее
        launched = await _launched(s, held)
    for item, raw in zip(items, raws, strict=True):
        row, sessions = raw.row, named.get(_low(raw.row.responsible), {})
        item.assignee = next(iter(sessions.values())) if row.responsible and len(sessions) == 1 else None
        if item.holder:
            view = (exact.get(row.holder_instance or "")
                    or named.get(_low(row.holder_session or row.lease_holder), {}).get(row.lease_holder))
            if model := launched.get((row.room, row.task_id)):
                view = (view or ExecutorView(name="Серверный агент")).model_copy(update={"model": model})
            item.holder.passport = view
    return items
