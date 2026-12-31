"""Снимок регистраций вне окна активности. Чтение не участвует в назначении задач."""
from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from sqlalchemy import String, and_, cast, func, or_, select, true, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Bundle
from vera_shared.db.engine import get_session
from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_office_registry import OfficeExecutorEventRow as Event
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import live_signal, pm_presence
from vera_shared.office.agent_names import agent_name, shown_model
from vera_shared.office.executors.broker_marks import BROKER_PREFIX
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room.lease_keys import RECOVERY_KEY

from dashboard.console.overview_contracts import RegisteredExecutor, SessionModel
from dashboard.console.passport_view import named_by, passport_view
from dashboard.console.presence import HORIZON, lease_ends, presence_now
from dashboard.poll_read import PollRead

# Серверный прогон входит один раз, поэтому на экране остаётся сутки, обычная сессия — неделю.
RUN_SHOWN, SESSION_SHOWN = timedelta(days=1), timedelta(days=7)
YIELD_EVERY = 100  # строк подряд: дальше поток отдаётся другим запросам
# Столбцы реестра, нужные снимку. Целые записи не строим: их около тысячи на каждое чтение.
_REG = Bundle("reg", Reg.executor_id, Reg.epoch, Reg.principal, Reg.status, Reg.last_seen_at, Reg.ready_until,
              Reg.projects_available, Reg.account, Reg.runtime, Reg.machine, Reg.account_label, Reg.account_provider,
              Reg.broker_account, Reg.plan, Reg.model, Reg.hardware, Reg.limits, Reg.limits_source,
              Reg.limits_measured_at)


def registration_reference(ident: str, epoch: int) -> str:
    """Публичная метка одной эпохи. Не раскрывать дескриптор и не склеивать переподключения."""
    return hashlib.sha256(f"{ident}:{epoch}".encode()).hexdigest()[:10]


def display_text(value: str | None) -> str | None:
    if not value or not value.isprintable() or re.search(r"li_\S+~|[^\s@]+@[^\s@]+\.[^\s@]+", value):
        return None
    return redact_view(value)


def _anonymous(kind: str | None, ident: str) -> str:
    """Без подписи клиента: окружение и метка, общая для всех эпох экземпляра."""
    return f"{kind or 'Экземпляр'} · {hashlib.sha256(ident.encode()).hexdigest()[:6]}"


def _latest(*kinds: str):
    return (select(Event.data).where(Event.executor_id == Reg.executor_id, Event.kind.in_(kinds))
            .order_by(Event.id.desc()).limit(1).correlate(Reg).scalar_subquery())


def _verified(now: datetime):
    """Пакетная проверка привязок 077 для комнаты Офиса, только на чтение."""
    version = (select(func.max(Grant.version))
               .where(Grant.room == Proof.room, Grant.project == Proof.project_key)
               .correlate(Proof).scalar_subquery())
    return (select(Proof.instance_id, Proof.epoch, Proof.principal, Proof.project_key,
                   Workspace.machine, Grant.principals)
            .join(Workspace, Workspace.workspace_id == Proof.workspace_id)
            .join(Grant, and_(Grant.room == Proof.room, Grant.project == Proof.project_key,
                              Grant.version == Proof.grant_version))
            .where(Proof.room == office_room(), Proof.expires_at > now,
                   Proof.grant_version == version, Workspace.revoked_at.is_(None),
                   Workspace.room == Proof.room, Workspace.project_key == Proof.project_key,
                   Workspace.repo == Proof.repo, Workspace.principal == Proof.principal)
            .subquery())


def _state(reg: Reg | None, current: bool, now: datetime) -> tuple[str, str]:
    if reg is None:
        return "instance_only", "room"
    if not current:
        return "reconnect", "epoch"
    if reg.status == "ready":
        if reg.ready_until is None or reg.ready_until <= now:
            return "expired", "probe"
        return "ready", "probe"
    if reg.status in ("busy", "sleeping", "quota", "offline"):
        return reg.status, "report"
    return reg.status, "registry"


def _seen_since(cut: datetime) -> Any:
    return or_(Instance.last_seen_at >= cut, Reg.last_seen_at >= cut, live_signal.beat_column() >= cut.isoformat())


def _recent(now: datetime) -> Any:
    server = Instance.principal.startswith(BROKER_PREFIX, autoescape=True)
    return or_(_seen_since(now - RUN_SHOWN), and_(~server, _seen_since(now - SESSION_SHOWN)))


def _shown(now: datetime, held_until: Any) -> Any:
    """Вход с живой арендой или недавно замеченный. Остальные из базы не удаляются, их имена хранит книга имён."""
    return or_(held_until.is_not(None), _recent(now))


def on_desk(now: datetime) -> Any:
    """Кого рисует стол: кто может быть на связи и чьё имя стоит держателем живой карточки."""
    session = Instance.client_info["session"].as_string()
    live = and_(Task.room == office_room(), Task.lease_until > now, Task.lease_holder.is_not(None))
    # Подзапросы не связаны со строкой: держателей десятки, и список читается один раз на всю выборку.
    return or_(_seen_since(now - HORIZON),
               Instance.instance_id.in_(select(Task.holder_instance).where(live, Task.holder_instance.is_not(None))),
               tuple_(Instance.principal, func.coalesce(session, "")).in_(
                   select(Task.lease_holder, func.coalesce(Task.holder_session, "")).where(
                       live, or_(Task.holder_session.is_not(None), Task.holder_instance.is_(None)))))


async def session_models(s: AsyncSession, now: datetime) -> list[SessionModel]:
    """Модели всех показанных сессий без остального паспорта."""
    session = Instance.client_info["session"].as_string()
    rows = await s.execute(
        select(Instance.principal, session, Instance.client_info["executor_model"].as_string(),
               Reg.model["declared"].as_string())
        .outerjoin(Reg, and_(Reg.executor_id == Instance.instance_id, Reg.epoch == Instance.epoch,
                             Reg.principal == Instance.principal))
        .where(_recent(now), session.is_not(None)).order_by(Instance.label, Instance.instance_id))
    clean = lru_cache(maxsize=None)(display_text)
    return [SessionModel(principal=who, session_name=name, model=model)
            for principal, raw, chosen, declared in rows
            if (who := clean(principal)) and (name := clean(raw))
            and (model := shown_model(clean(chosen), named_by({"declared": declared}, None)[0]))]


#: Сводка и экран «Агенты» открываются вместе и ждут одно чтение. После него ничего не хранится.
_running = {desk: PollRead[list[RegisteredExecutor]](ttl=0) for desk in (False, True)}


async def current_registrations(now: datetime, desk: bool = False) -> list[RegisteredExecutor]:
    """Общий снимок для одновременных читателей: строки не менять, а копировать."""
    async def build() -> list[RegisteredExecutor]:
        async with get_session() as s:
            return await registrations(s, now, desk)
    return await _running[desk].get(build)


async def registrations(s: AsyncSession, now: datetime, desk: bool = False) -> list[RegisteredExecutor]:
    """Одна выборка для показанных экземпляров (`_shown`), без соединения по подписям сессий.

    `desk` — только нужные столу (`on_desk`) и те, чьи замеры лимитов входят в окна общего аккаунта."""
    held, started = lease_ends(now)
    wanted = on_desk(now) if desk else true()
    measured = cast(Reg.limits, String).not_in(("[]", "null"))
    verified = _verified(now)
    access = verified.c
    query = (select(Instance.instance_id, Instance.label, Instance.principal, Instance.epoch,
                    Instance.last_seen_at, Instance.client_info, _REG, _latest("hello", "reconnect"), _latest("state"),
                    access.project_key, access.principals, held, started, wanted)
             .select_from(Instance)
             .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
             .outerjoin(verified, and_(
                 access.instance_id == Reg.executor_id, access.epoch == Reg.epoch,
                 access.principal == Reg.principal, access.machine == Reg.machine))
             .where(_shown(now, held), or_(wanted, measured) if desk else true())
             .order_by(Instance.label, Instance.instance_id, access.project_key))
    result: dict[str, RegisteredExecutor] = {}
    # Project names, models and device labels repeat. Never retain their input across snapshots.
    clean, mask = lru_cache(maxsize=None)(display_text), lru_cache(maxsize=None)(redact_view)
    for n, (ident, label, principal, epoch, seen, info, reg, hello, report, project, principals,
            held_until, work_until, wanted_here) in enumerate(await s.execute(query), 1):
        if n % YIELD_EVERY == 0:
            await asyncio.sleep(0)
        if reg.executor_id is None:
            reg = None  # у экземпляра нет записи реестра
        current = reg is not None and reg.epoch == epoch and reg.principal == principal
        if ident not in result:
            status, source = _state(reg, current, now)
            pulse = max(seen, reg.last_seen_at) if current else seen
            if status != "disabled" and pm_presence.detached(info or {}, epoch, pulse, now):
                status, source = "offline", "registry"
            checked = (current and (hello or {}).get("account_checked") is True
                       and hello.get("epoch") == epoch and reg.account == principal)
            quota = (report or {}).get("quota_state") if current and (report or {}).get("epoch") == epoch else None
            claimed = reg.projects_available if current else []
            passport = passport_view(reg if current else None, mask)
            own = clean(label) or _anonymous(clean(reg.runtime if reg else None) or clean(principal), ident)
            session = clean((info or {}).get("session"))
            machine = clean(reg.machine) if current else None
            found = presence_now(principal, epoch, info, seen, reg, held_until, work_until, now)
            result[ident] = RegisteredExecutor(
                reference=registration_reference(ident, epoch),
                configured_model=shown_model(clean((info or {}).get("executor_model")), passport.declared_model),
                recovery_bound=bool((info or {}).get(RECOVERY_KEY)),
                label=agent_name(principal, session, own, clean(passport.hardware.get("name")), machine),
                raw_label=own, session_name=session,
                principal=clean(principal) or "Не указано",
                account=clean(principal) if checked else None,
                runtime=clean(reg.runtime) if current else None,
                machine=machine,
                status=status, status_source=source,
                last_seen_at=pulse, alive=found.alive,
                presence=found.state, presence_until=found.until,
                ready_until=reg.ready_until if status == "ready" else None,
                claimed_projects=[name for key in claimed if isinstance(key, str) and (name := clean(key))],
                verified_projects=[], quota_report=quota if quota in ("ok", "low", "exhausted") else None,
                passport=passport, on_desk=bool(wanted_here))
        if current and reg.status != "disabled" and project and principal in principals:
            result[ident].verified_projects.append(project)
    return list(result.values())
