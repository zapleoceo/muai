"""Снимок регистраций вне окна активности. Чтение не участвует в назначении задач."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_office_access import OfficeAccessResultRow as Proof
from vera_shared.db.models_office_access import OfficeAccessWorkspaceRow as Workspace
from vera_shared.db.models_office_registry import OfficeExecutorEventRow as Event
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_office_routing import OfficeProjectGrantRow as Grant
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import pm_presence
from vera_shared.office.agent_names import agent_name, shown_model
from vera_shared.office.intake_common import office_room
from vera_shared.redact_view import redact_view
from vera_shared.room.hub_pairing import verified_clients
from vera_shared.room.lease_keys import RECOVERY_KEY

from dashboard.console.overview_contracts import PassportView, RegisteredExecutor
from dashboard.console.passport_view import passport_view
from dashboard.console.presence import lease_ends, presence_now
from dashboard.console.vera.room_access_guard import binding_ref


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


def visible_name(principal: str, own: str, info: dict | None, reg: Reg | None, passport: PassportView) -> str:
    """Имя для показа. reg — только запись текущей эпохи; для сверок остаётся исходная подпись."""
    return agent_name(principal, display_text((info or {}).get("session")), own,
                      display_text(passport.hardware.get("name")),
                      display_text(reg.machine) if reg else None)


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


async def registrations(s: AsyncSession, now: datetime) -> list[RegisteredExecutor]:
    """Одна выборка для всех экземпляров, без соединения по подписям сессий."""
    verified = _verified(now)
    access = verified.c
    query = (select(Instance.instance_id, Instance.label, Instance.principal, Instance.epoch,
                    Instance.last_seen_at, Instance.client_info, Reg, _latest("hello", "reconnect"), _latest("state"),
                    access.project_key, access.principals, *lease_ends(now))
             .select_from(Instance)
             .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
             .outerjoin(verified, and_(
                 access.instance_id == Reg.executor_id, access.epoch == Reg.epoch,
                 access.principal == Reg.principal, access.machine == Reg.machine))
             .order_by(Instance.label, Instance.instance_id, access.project_key)
             .execution_options(populate_existing=True))
    eligible: set[tuple[str, int]] = set()
    result: dict[str, RegisteredExecutor] = {}
    for (ident, label, principal, epoch, seen, info, reg, hello, report, project, principals,
         held_until, work_until) in await s.execute(query):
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
            passport = passport_view(reg if current else None)
            own = (display_text(label)
                   or _anonymous(display_text(reg.runtime if reg else None) or display_text(principal), ident))
            found = presence_now(principal, epoch, info, seen, reg, held_until, work_until, now)
            result[ident] = RegisteredExecutor(
                reference=registration_reference(ident, epoch),
                configured_model=shown_model(display_text((info or {}).get("executor_model")), passport.declared_model),
                recovery_bound=bool((info or {}).get(RECOVERY_KEY)),
                label=visible_name(principal, own, info, reg if current else None, passport), raw_label=own,
                session_name=display_text((info or {}).get("session")),
                principal=display_text(principal) or "Не указано",
                account=display_text(principal) if checked else None,
                runtime=display_text(reg.runtime) if current else None,
                machine=display_text(reg.machine) if current else None,
                status=status, status_source=source,
                last_seen_at=pulse, alive=found.alive,
                presence=found.state, presence_until=found.until,
                ready_until=reg.ready_until if status == "ready" else None,
                claimed_projects=[name for key in claimed if isinstance(key, str) and (name := display_text(key))],
                verified_projects=[], quota_report=quota if quota in ("ok", "low", "exhausted") else None,
                passport=passport)
        if current and result[ident].alive and result[ident].status not in ("disabled", "offline"):
            eligible.add((ident, epoch))
        if current and reg.status != "disabled" and project and principal in principals:
            result[ident].verified_projects.append(project)
    for (ident, bound_epoch), client_id in (await verified_clients(s, eligible)).items():
        result[ident].hub_room_ref = binding_ref(ident, bound_epoch, client_id)
        result[ident].hub_client_id = client_id
    return list(result.values())
