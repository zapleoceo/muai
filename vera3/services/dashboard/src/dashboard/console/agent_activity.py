"""Последние направленные события и состояния работы по личным карточкам Офиса."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import String, and_, case, cast, literal, null, or_, select, union_all
from sqlalchemy.orm import load_only
from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow as Call
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.employee_roles import role_for_tool
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view

from dashboard.console.activity import LABELS
from dashboard.console.areas import PERSONAL, area_of, load_rules
from dashboard.console.employee_tasks import recent_choices
from dashboard.console.station_signals import StationSignal, station_signals

WINDOW = timedelta(hours=6)
HANDOFF_WINDOW = timedelta(hours=1)
LIMIT = 35
SCAN_LIMIT = 512
TRANSFERS = ("handoff_offer", "handoff_accept")
OFFERS = ("offer_sent", "offer_accepted")
WORK = ("claimed", "progress", "blocked", "unblocked", "resumed", "waiting", "done")
DIRECT = {"request": "Запрос агенту", "question": "Вопрос агенту"}


class AgentActivityActor(BaseModel):
    agent: str
    session: str | None = None
    reference: str | None = None


class AgentActivityItem(BaseModel):
    id: str
    at: datetime
    kind: str
    label: str
    room: str
    task_id: str
    title: str
    source: AgentActivityActor
    target: AgentActivityActor | None = None
    #: номер предложения, общий у предложения и его принятия
    offer_id: str | None = None


class BrokerActivity(BaseModel):
    id: str
    at: datetime
    agent: str
    success: bool
    role: str | None = None
    reason: str | None = None


class AgentActivityView(BaseModel):
    generated_at: datetime
    items: list[AgentActivityItem]
    #: все предложения и принятия за час: счётчику мало последних записей из items
    handoffs: list[AgentActivityItem]
    broker: list[BrokerActivity]
    #: последний след участков без своей сессии
    stations: dict[str, StationSignal] = {}


def _actor(agent: str | None, session: str | None = None) -> AgentActivityActor | None:
    if not agent or agent != redact_view(agent):
        return None
    return AgentActivityActor(
        agent=agent,
        session=session if session and session == redact_view(session) else None,
    )


def _events(room: str, since: datetime, until: datetime):
    empty = cast(null(), String)
    journal = select(
        literal("event").label("stream"), Event.id, Event.at, Event.task_id, Event.kind,
        Event.agent.label("actor"), Event.session.label("actor_session"),
        case((Event.kind == "handoff_accept", Event.data["from"].as_string()),
             (Event.kind == "handoff_offer", Event.data["to"].as_string())).label("peer"),
        Event.data["executor_id"].as_string().label("instance_id"),
        Event.data["offer_id"].as_string().label("offer_id"),
    ).where(
        Event.room == room, Event.at.between(since, until), Event.kind.in_((*TRANSFERS, *OFFERS, *WORK)),
        or_(Event.kind != "handoff_offer", Event.data["action"].as_string() == "offer"),
        or_(Event.kind != "claimed", Event.data["via"].as_string().is_distinct_from("office_accept")),
    ).order_by(Event.at.desc(), Event.id.desc()).limit(SCAN_LIMIT).subquery()
    requests = select(literal("message"), Message.id, Message.created_at, Message.task_id, Message.status,
                      Message.from_agent, Message.from_session, Message.to_agent, empty, empty).where(
        Message.room == room, Message.created_at.between(since, until),
        Message.status.in_(DIRECT), Message.task_id.is_not(None),
        Message.to_agent != "", Message.from_agent != Message.to_agent,
        # Такой запрос записывается вместе с handoff_offer и уже показан как передача.
        ~Message.message_id.startswith("handoff-"),
    ).order_by(Message.created_at.desc(), Message.id.desc()).limit(SCAN_LIMIT).subquery()
    candidates = union_all(select(journal), select(requests)).subquery()
    # Ограничиваем оба источника и общий журнал перед чтением карточек и истории.
    return (select(candidates)
            .order_by(candidates.c.at.desc(), candidates.c.stream, candidates.c.id.desc())
            .limit(SCAN_LIMIT).subquery())


def _direction(data, instance: str | None, prior_session: str | None):
    actor = _actor(data.actor, data.actor_session)
    if data.kind in OFFERS:
        # Офер фиксирует экземпляр, но не эпоху регистрации; время не доказывает сессию.
        return _actor("dispatcher"), _actor(
            data.actor if data.kind == "offer_accepted" else instance,
            data.actor_session if data.kind == "offer_accepted" else None,
        )
    if data.kind == "handoff_accept":
        return _actor(data.peer, prior_session), actor
    return actor, _actor(data.peer)


async def agent_activity() -> AgentActivityView:
    now = datetime.now(UTC)
    since, until = (now - WINDOW).replace(tzinfo=None), now.replace(tzinfo=None)
    room, rules = office_room(), load_rules()
    journal = _events(room, since, until)
    prior_session_at = (
        select(Event.session)
        .where(journal.c.kind == "handoff_accept", Event.room == room, Event.task_id == journal.c.task_id,
               Event.kind == "handoff_offer", Event.agent == journal.c.peer, Event.id < journal.c.id,
               Event.data["action"].as_string() == "offer", Event.data["to"].as_string() == journal.c.actor,
               Event.data["offer_id"].as_string() == journal.c.offer_id)
        .order_by(Event.id.desc())
        .limit(1)
        .correlate(journal)
        .scalar_subquery()
    )
    query = (
        select(journal, Task, Instance.principal, prior_session_at)
        .join(Task, and_(Task.room == room, Task.task_id == journal.c.task_id))
        .outerjoin(Instance, Instance.instance_id == journal.c.instance_id)
        .options(load_only(Task.title, Task.project, Task.paths, Task.refs))
        .order_by(journal.c.at.desc(), journal.c.stream, journal.c.id.desc())
    )
    items: list[AgentActivityItem] = []
    handoffs: list[AgentActivityItem] = []
    hour_ago = until - HANDOFF_WINDOW
    async with get_session() as db:
        for row in await db.execute(query):
            data = row._mapping
            if len(items) == LIMIT and data.at < hour_ago:
                break
            task, principal, prior_session = row[-3:]
            if area_of(task, rules) != PERSONAL or redact_view(task.task_id) != task.task_id:
                continue
            source, target = _direction(data, principal, prior_session)
            if source is None or (target is None and (data.kind in TRANSFERS or data.kind in DIRECT)):
                continue
            title = " ".join(redact_view(task.title or "").split())
            if len(title) > 160:
                title = title[:159].rstrip() + "…"
            kind = data.kind
            item = AgentActivityItem(
                id=f"{data.stream}:{data.id}", at=data.at.replace(tzinfo=UTC), kind=kind,
                label=DIRECT[kind] if data.stream == "message" else LABELS[kind],
                room=room, task_id=task.task_id, title=title or task.task_id, source=source, target=target,
                offer_id=data.offer_id,
            )
            if len(items) < LIMIT:
                items.append(item)
            if kind in (*TRANSFERS, *OFFERS) and data.at >= hour_ago:
                handoffs.append(item)
        # Limit by receipt id first. No scan of the entire accounting history on each refresh.
        receipts = await db.execute(
            select(Call.id, Call.created_at, Call.meter["agent"].as_string(), Call.success)
            .order_by(Call.id.desc()).limit(48)
        )
        broker = [
            BrokerActivity(id=f"call:{key}", at=at.replace(tzinfo=UTC), agent=agent, success=ok,
                           role=role_for_tool(agent))
            for key, at, agent, ok in receipts if since <= at <= until and agent in CATALOG
        ][:16]
        stations = await station_signals(db, room, until)
    choices = await recent_choices(since.replace(tzinfo=UTC))
    broker.extend(BrokerActivity(**row) for row in choices)
    broker.sort(key=lambda call: call.at, reverse=True)
    return AgentActivityView(generated_at=now, items=items, handoffs=handoffs, broker=broker,
                             stations=stations)
