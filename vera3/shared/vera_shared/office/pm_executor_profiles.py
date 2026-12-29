"""Resolve active executor registrations and their declared models."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select

from vera_shared.db.models_office_registry import OfficeExecutorReportRow as Report
from vera_shared.db.models_office_registry import OfficeExecutorRow as Reg
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow as Instance
from vera_shared.office import personal_keepers, pm_presence
from vera_shared.office.executors.broker_marks import BROKER_PREFIX


async def profiles(db, now: datetime, *,
                   unknown: bool = False, epochs: dict[str, int] | None = None) -> dict[str, tuple[str, str, str | None]]:
    """Instance -> principal, session, declared model. Never guess from the session name.

    unknown: also a live session that has declared no model, with None, for a PM card that only
    ranks it lower and for a personal card. Every other reader needs the declared model."""
    await personal_keepers.refresh(db)  # the callers divide the sessions by the owner's list
    latest = (select(Report.id).where(Report.executor_id == Instance.instance_id)
              .order_by(Report.at.desc(), Report.id.desc())
              .limit(1).correlate(Instance).scalar_subquery())
    # office_wait renews the authenticated v2 registration, not Room or a model report.
    # The outer join pins the instance. A reconnect invalidates the old ready window.
    ready_server = and_(Reg.principal.startswith(BROKER_PREFIX), Reg.principal == Instance.principal,
                        Reg.epoch == Instance.epoch, Reg.status == "ready", Reg.ready_until > now)
    query = (select(Instance, Reg, Report.at, Report.body)
             .outerjoin(Reg, Reg.executor_id == Instance.instance_id)
             .outerjoin(Report, Report.id == latest)
             .where(or_(Instance.last_seen_at.between(now - timedelta(minutes=15), now),
                        Report.at.between(now - timedelta(minutes=30), now), ready_server))
             .execution_options(populate_existing=True))
    found = {}
    for inst, reg, at, body in await db.execute(query):
        info = inst.client_info or {}
        session = info.get("session") or inst.label
        if not isinstance(session, str) or not session:
            continue
        registered_recently = now - timedelta(minutes=15) <= inst.last_seen_at <= now
        model = info.get("executor_model") if registered_recently else None
        current = reg and reg.epoch == inst.epoch and reg.principal == inst.principal
        seen = max(inst.last_seen_at, reg.last_seen_at) if current else inst.last_seen_at
        if pm_presence.detached(info, inst.epoch, seen, now):
            continue
        if current:
            if (reg.status in {"disabled", "offline", "sleeping", "quota"}
                    or reg.quota_state == "exhausted" or (reg.paused_until and reg.paused_until > now)):
                continue
            if at and now - timedelta(minutes=30) <= at <= now and isinstance(reg.model, dict):
                declared = reg.model.get("declared")
                if declared and (body or {}).get("model") == reg.model:
                    model = declared
        if isinstance(model, str) and model:
            found[inst.instance_id] = (inst.principal, session, model)
        elif unknown:
            found[inst.instance_id] = (inst.principal, session, None)
        if epochs is not None and inst.instance_id in found:
            epochs[inst.instance_id] = inst.epoch
    return found
