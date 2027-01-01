"""Экран «Агенты»: сессии по аккаунтам с лимитами и состоянием, счётчики и карточка диспетчера.

Только чтение уже собранных данных (паспорт v3, реестр, карточки комнаты). Прав не выдаёт и не меняет;
ничего недостающего не выдумывает: нет данных — поле пустое, а паспорт помечен неполным.
"""
from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorEventRow as Event
from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.llm.agent_registry import CATALOG
from vera_shared.llm.queue_route import (
    MEDIA_VISION_QUEUE,
    SESSION_PARSER_QUEUE,
    TRIAGE_QUEUE,
)
from vera_shared.office import live_signal, pm_presence
from vera_shared.office.agent_names import UNKNOWN_MODEL_TITLE, shown_model
from vera_shared.office.batch_stages import batch_now, reserved
from vera_shared.office.intake_common import office_room
from vera_shared.office.pick import reserve
from vera_shared.office.registry.passport import RuntimeSettings
from vera_shared.room.task_status import HELD_STATUSES
from vera_shared.timeutil import utc_naive_now

from dashboard.console import outbound
from dashboard.console.agents_contracts import (
    AccountGroup,
    AgentCounters,
    AgentSession,
    AgentsScreen,
    DispatcherCard,
    LimitBar,
    ManagedAgent,
)
from dashboard.console.agents_dispatcher import dispatcher_card
from dashboard.console.overview_contracts import RegisteredExecutor
from dashboard.console.overview_repo import task_brief
from dashboard.console.registrations import (
    current_registrations,
    on_desk,
    registration_reference,
)

log = logging.getLogger(__name__)
STALE_AFTER_S = int(pm_presence.REPORT_INTERVAL.total_seconds())
SAME_RESET_S = 60


def _count(raw: Any, waiting: Collection[str] = ()) -> tuple[int, int]:
    """(карточек в работе, субагентов) из самоотчёта work; чужой формат не роняет экран.
    waiting: выданные вместе с другими и не начатые, их сессия называет, но не ведёт."""
    if not isinstance(raw, list):
        return 0, 0
    items = [w for w in raw if isinstance(w, dict) and w.get("task_id") not in waiting]
    return len(items), sum(w["subagents"] for w in items
                           if isinstance(w.get("subagents"), int) and not isinstance(w["subagents"], bool)
                           and w["subagents"] > 0)


def _model(r: RegisteredExecutor) -> str | None:
    return shown_model(r.passport.declared_model, r.configured_model)


def missing_passport(r: RegisteredExecutor) -> list[str]:
    """Каких обязательных данных нет: модель, компьютер, аккаунт подписки, лимиты."""
    p = r.passport
    checks = {"model": _model(r) not in (None, UNKNOWN_MODEL_TITLE),
              "hardware": p.hardware.get("name") or r.machine,
              "account": p.account_label or p.broker_account, "limits": p.limits}
    return [name for name, value in checks.items() if not value]


def _session(r: RegisteredExecutor, work: Any, reported_at: datetime | None,
             now: datetime, leases: list[RoomTaskRow] | None = None,
             runtime_settings: RuntimeSettings | None = None, waiting: Collection[str] = ()) -> AgentSession:
    stale = reported_at is None or not 0 <= (now - reported_at).total_seconds() <= STALE_AFTER_S
    # устаревший самоотчёт: «в работе» из него не считаем, иначе сессия вечно «занята»
    cards, subagents = (0, 0) if stale else _count(work, waiting)
    if leases:
        reported = {w.get("task_id") for w in work if isinstance(w, dict) and isinstance(w.get("task_id"), str)} \
            if not stale and isinstance(work, list) else set()
        cards += len({task.task_id for task in leases} - reported)
    status = "busy" if r.alive and cards and r.status in ("enrolling", "instance_only", "ready") else r.status
    missing = missing_passport(r)
    return AgentSession(
        reference=r.reference, label=r.label, session_name=r.session_name, machine=r.machine, runtime=r.runtime,
        model=_model(r), effort=r.passport.model_effort,
        status=status, alive=r.alive, presence=r.presence, presence_until=r.presence_until,
        reported_at=reported_at, runtime_settings=None if stale else runtime_settings,
        stale=stale, cards_in_work=cards, current_task=task_brief(leases[0]) if leases else None,
        subagents=subagents, passport_complete=not missing,
        passport_missing=missing)


def _naive(at: datetime | None) -> datetime | None:
    """Наивный UTC: aware и наивные времена сравнивать нельзя."""
    return at.astimezone(UTC).replace(tzinfo=None) if at is not None and at.tzinfo else at


def _windows(members: list[RegisteredExecutor]) -> list[LimitBar]:
    """По каждому окну — самый свежий замер; сбросы у сессий одного аккаунта разошлись — mismatch."""
    best: dict[str, LimitBar] = {}
    resets: dict[str, list[datetime]] = {}
    for r in members:
        for w in r.passport.limits or []:
            at = _naive(w.measured_at or r.passport.limits_measured_at)
            reset = _naive(w.resets_at)
            if reset:
                resets.setdefault(w.window, []).append(reset)
            old = best.get(w.window)
            if old is None or (at and (old.measured_at is None or at > old.measured_at)):
                best[w.window] = LimitBar(window=w.window, percent_used=w.percent_used,
                                          resets_at=reset, measured_at=at)
    for window, bar in best.items():
        times = resets.get(window, [])
        bar.mismatch = len(times) > 1 and (max(times) - min(times)).total_seconds() > SAME_RESET_S
    return list(best.values())


def _limits_source(members: list[RegisteredExecutor]) -> str | None:
    """Источник показанных окон; окон нет — причина у сессий на связи, а не у прежних."""
    for group in ([r for r in members if r.passport.limits],
                  [r for r in members if r.status != "offline"], members):
        if sources := {r.passport.limits_source for r in group if r.passport.limits_source}:
            return next(iter(sources)) if len(sources) == 1 else "mixed"
    return None


GroupId = tuple[str, str, str] | None


def _group_key(r: RegisteredExecutor) -> tuple[GroupId, str | None, str | None]:
    """Группа — пара (провайдер, ярлык), а не склеенная строка: «a:b»+«c» и «a»+«b:c» не сливаются."""
    p = r.passport
    if p.account_label and p.account_provider:
        provider = p.account_provider.casefold()
        return ("provider", provider, p.account_label), p.account_label, provider
    if p.broker_account:
        # учётка брокера: email нет, группа — среда (claude/codex) и имя учётки
        return ("broker", (r.runtime or "").casefold(), p.broker_account), None, None
    # Office principals are shared across independent subscriptions.
    if p.account_label or p.limits or p.plan or p.account_provider:
        return ("session", "", r.reference), p.account_label, p.account_provider
    return None, None, None


def _public_key(group: GroupId) -> str | None:
    """Однозначный ключ для интерфейса: двоеточие внутри частей кодируется."""
    if group is None:
        return None
    kind, provider, label = group
    quoted = [quote(x, safe="@.+-_") for x in (provider, label)]
    if kind in ("provider", "broker"):
        return f"{kind}:{quoted[0]}:{quoted[1]}"
    return f"session:{label}"


def build_groups(rows: list[RegisteredExecutor], work: dict[str, Any],
                 reported: dict[str, datetime], now: datetime,
                 leases: dict[str, list[RoomTaskRow]] | None = None,
                 settings: dict[str, RuntimeSettings] | None = None,
                 waiting: Collection[str] = ()) -> list[AccountGroup]:
    grouped: dict[GroupId, list[RegisteredExecutor]] = {}
    heads: dict[GroupId, tuple[str | None, str | None]] = {}
    for r in rows:
        key, label, provider = _group_key(r)
        grouped.setdefault(key, []).append(r)
        heads.setdefault(key, (label, provider))
    groups = []
    for key, members in grouped.items():
        sessions = sorted((_session(r, work.get(r.reference), reported.get(r.reference), now,
                                    (leases or {}).get(r.reference), (settings or {}).get(r.reference), waiting)
                           for r in members), key=lambda x: (not x.alive, x.label))
        plans = sorted({r.passport.plan for r in members if r.passport.plan})
        groups.append(AccountGroup(
            key=_public_key(key), label=heads[key][0], provider=heads[key][1],
            broker_account=key[2] if key is not None and key[0] == "broker" else None,
            plan=", ".join(plans) or None,
            limits_source=_limits_source(members),
            windows=_windows(members), sessions=sessions))
    return sorted(groups, key=lambda g: (g.key is None, g.provider or "", g.label or "",
                                         g.broker_account or ""))


async def _registration_starts(s: AsyncSession, wanted: Any) -> dict[str, datetime]:
    """Начало текущей регистрации: первое hello/reconnect с эпохой, равной эпохе реестра."""
    first = (select(func.min(Event.id)).join(Reg, Reg.executor_id == Event.executor_id)
             .join(Instance, and_(Instance.instance_id == Reg.executor_id, Instance.epoch == Reg.epoch))
             .where(Event.kind.in_(("hello", "reconnect", "room_report")),
                    Event.data["epoch"].as_integer() == Reg.epoch, wanted).group_by(Event.executor_id))
    return dict((await s.execute(select(Event.executor_id, Event.at).where(Event.id.in_(first)))).all())


async def _self_reports(s: AsyncSession, wanted: Any = true()) -> tuple[dict[str, Any], dict[str, datetime], dict[str, RuntimeSettings]]:
    """work и время последнего самоотчёта по ссылке экземпляра (хэш id и эпохи, как в реестре).

    Считаются только отчёты не раньше начала текущей регистрации. Нет надёжной привязки
    (события регистрации нет) или после неё отчёта не было — «нет данных»: ни время, ни work
    прежнего подключения не наследуются."""
    starts = await _registration_starts(s, wanted)
    latest = (select(Report.id).where(Report.executor_id == Reg.executor_id)
              .order_by(Report.at.desc(), Report.id.desc()).limit(1).correlate(Reg).scalar_subquery())
    query = (select(Reg.executor_id, Reg.epoch, Reg.work, Report.at, Report.body["runtime_settings"])
             .join(Report, Report.id == latest)
             .join(Instance, Instance.instance_id == Reg.executor_id).where(wanted))
    work: dict[str, Any] = {}
    reported: dict[str, datetime] = {}
    settings: dict[str, RuntimeSettings] = {}
    for executor_id, epoch, raw, at, declaration in await s.execute(query):
        if executor_id not in starts or at < starts[executor_id]:
            continue
        ref = registration_reference(executor_id, epoch)
        work[ref] = raw
        reported[ref] = at
        if isinstance(declaration, dict) and declaration.get("epoch") == epoch:
            try:
                settings[ref] = RuntimeSettings.model_validate(declaration.get("declaration"))
            except ValidationError:
                continue
    return work, reported, settings


async def _live_tasks(s: AsyncSession, now: datetime) -> tuple[dict[str, list[RoomTaskRow]], set[str]]:
    """Only a live lease bound to this authenticated instance or its explicit Room session.
    The second value names the cards given in a batch whose work has not begun: they are not among the first."""
    task = RoomTaskRow
    binding = or_(
        and_(task.holder_instance == Instance.instance_id, task.holder_epoch == Instance.epoch),
        and_(task.holder_instance.is_(None), task.holder_session.is_not(None),
             task.holder_session == Instance.client_info["session"].as_string(),
             Instance.created_at <= task.updated_at))
    query = select(Instance.instance_id, Instance.epoch, task, batch_now(task)).join(
        task, and_(task.lease_holder == Instance.principal, binding)).where(
            task.room == office_room(), task.status.in_(HELD_STATUSES), task.lease_until > now
        ).order_by(task.updated_at.desc(), task.task_id)
    matches: dict[str, list[tuple[str, RoomTaskRow]]] = {}
    held = []
    for ident, epoch, row, batch in await s.execute(query):
        held.append((row, batch))
        matches.setdefault(row.task_id, []).append((registration_reference(ident, epoch), row))
    waiting = {task_id for _, task_id in await reserved(s, held, now)}
    leases: dict[str, list[RoomTaskRow]] = {}
    for task_id, bindings in matches.items():
        if len(bindings) == 1 and task_id not in waiting:
            reference, row = bindings[0]
            leases.setdefault(reference, []).append(row)
    return leases, waiting


async def _unassigned(s: AsyncSession, now: datetime) -> int:
    return await s.scalar(select(func.count()).select_from(RoomTaskRow).where(
        RoomTaskRow.room == office_room(), RoomTaskRow.status == "open",
        (RoomTaskRow.lease_holder.is_(None)) | (RoomTaskRow.lease_until <= now))) or 0


async def _dispatcher(s: AsyncSession, now: datetime) -> DispatcherCard:
    """Нет таблиц или ошибка чтения — карточка «нет данных», остальной экран не страдает.
    Сбой пишется в журнал (`outbound`): вид ошибки и длительность, без текста."""
    try:
        async with (
            outbound.watch("agents screen source failed", logger=log, source="dispatcher"),
            s.begin_nested(),
        ):
            return await dispatcher_card(s, now)
    except Exception:  # noqa: BLE001 — записан в журнал; недоступность источника не роняет экран
        return DispatcherCard(available=False)


def _managed() -> list[ManagedAgent]:
    # Broker and Sniffer own the settings. Listing services must not perform a remote
    # call on each pulse or imply that an available queue means the worker is running.
    return [
        ManagedAgent(id="sniffer", name="SnifferBot", queue_name="agent.sniffer",
                     description="Ищет объявления в каталоге и проверяет соответствие запросу."),
        ManagedAgent(id="otk", name="ОТК", queue_name=CATALOG["otk"][2],
                     description="Проверка кода отключена; очередь служит второму взгляду диспетчера."),
        ManagedAgent(id="finance", name="Финансист", queue_name=CATALOG["finance"][2],
                     description="Сверяет платежи и обязательства. Отвечают только модели по подписке."),
        ManagedAgent(id="triage", name="Разбор входящих", queue_name=TRIAGE_QUEUE,
                     description="Определяет тему и содержание поступивших событий."),
        ManagedAgent(id="media-vision", name="Распознавание изображений", queue_name=MEDIA_VISION_QUEUE,
                     description="Извлекает текст и сведения из изображений."),
        ManagedAgent(id="session-parser", name="Разбор сессий", queue_name=SESSION_PARSER_QUEUE,
                     description="Извлекает итоги и решения из рабочих сессий."),
    ]


async def agents_screen(desk: bool = False) -> AgentsScreen:
    """`desk`: лимиты по всем замерам аккаунта, а сессии только нужные столу (`on_desk`)."""
    now = utc_naive_now()
    rows = await current_registrations(now, desk)
    async with get_session() as s:
        work, reported, settings = await _self_reports(s, on_desk(now) if desk else true())
        leases, waiting = await _live_tasks(s, now)
        cards = await _unassigned(s, now)
        dispatcher = await _dispatcher(s, now)
        percent = (await reserve.current(s)).percent
    groups = build_groups(rows, work, reported, now, leases, settings, waiting)
    if desk:
        wanted = {r.reference for r in rows if r.on_desk}
        groups = [g.model_copy(update={"sessions": kept}) for g in groups
                  if (kept := [x for x in g.sessions if x.reference in wanted])]
    sessions = [x for g in groups for x in g.sessions]
    counters = AgentCounters(
        total=len(sessions), alive=sum(x.alive for x in sessions),
        busy=sum(x.presence == live_signal.WORKING for x in sessions),
        unassigned_cards=cards)
    return AgentsScreen(generated_at=now, stale_after_s=STALE_AFTER_S,
                        counters=counters, dispatcher=dispatcher, accounts=groups, managed=_managed(),
                        reserve_percent=percent)


__all__ = ["agents_screen", "build_groups", "missing_passport"]
