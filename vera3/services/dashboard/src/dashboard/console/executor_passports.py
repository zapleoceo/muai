"""Кто за карточкой: понятное имя и модель из паспорта исполнителя. Только показ, одним запросом."""
from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office.agent_names import agent_name, model_title, shown_model
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.intake_common import office_room
from vera_shared.room.lease_keys import SESSION_KEY
from vera_shared.room.personal import is_personal

from dashboard.console.contracts import ExecutorView, QueueItem
from dashboard.console.passport_view import passport_view
from dashboard.console.registrations import display_text
from dashboard.console.revision_view import enrich
from dashboard.tasks_service import TaskItem


def _low(value: str | None) -> str:
    return (value or "").strip().lower()


def _view(principal: str, label: str | None, session: str | None, info: dict, reg: Reg | None) -> ExecutorView:
    passport = passport_view(reg)
    model = shown_model(passport.declared_model, display_text(info.get("executor_model")))
    return ExecutorView(name=agent_name(principal, session, display_text(label), display_text(passport.hardware.get("name")),
                                        display_text(reg.machine) if reg else None),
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


async def _pm_reasons(s: AsyncSession, raws: list[TaskItem]) -> dict[str, str]:
    room = office_room()
    eligible = {row.task_id: row for item in raws for row in (item.row,) if row.room == room
                and row.responsible and not is_personal(row)
                and any(ref.get("kind") == "source" and ref.get("ref") == "office_pm:" + row.task_id
                        for ref in row.refs or () if isinstance(ref, dict))}
    if not eligible:
        return {}
    pm = ConsoleStudioItemRow
    rows = await s.execute(select(pm.id, pm.body).where(pm.kind == "office_pm", pm.id.in_(eligible)))
    return {key: reason for key, body in rows
            if body.get("project") == eligible[key].project and body.get("responsible") == eligible[key].responsible
            and isinstance(body.get("executor_reason"), str) and (reason := display_text(body["executor_reason"]))}


async def with_passports(items: list[QueueItem], raws: list[TaskItem]) -> list[QueueItem]:
    """Держатель находится по экземпляру, иначе по агенту и сессии. Ответственный записан только именем:
    если его носят разные агенты, паспорт не выбираем."""
    await enrich(items, raws)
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
        reasons = await _pm_reasons(s, raws)
    for item, raw in zip(items, raws, strict=True):
        row, sessions = raw.row, named.get(_low(raw.row.responsible), {})
        if row.room == office_room():
            item.assignment_reason = reasons.get(row.task_id)
        item.assignee = next(iter(sessions.values())) if row.responsible and len(sessions) == 1 else None
        if item.holder:
            view = (exact.get(row.holder_instance or "")
                    or named.get(_low(row.holder_session or row.lease_holder), {}).get(row.lease_holder))
            if model := launched.get((row.room, row.task_id)):
                view = (view or ExecutorView(name=agent_name(row.lease_holder))).model_copy(update={"model": model})
            item.holder.passport = view
    return items
