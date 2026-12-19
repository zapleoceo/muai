"""office_wait (пробы; оферы канарейки E4 — только живому ready) и office_probe_result поверх SOL B.

Проба доказывает живость экземпляра текущей эпохи, а не доступ к проекту (room #8791).
Сервер хранит лишь дайджест challenge, поэтому утерянный challenge не переотправляется:
после паузы открытая проба атомарно заменяется новой (старая → expired), не больше
MAX_PROBES_PER_EPOCH на эпоху. Повтор того же ответа на уже засчитанную пробу возвращает
исторический исход (ready_until из журнала засчитывания) без записи и без продления окна;
текущая готовность отдаётся отдельно (ProbeReply) и после истечения окна — не ready."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow, OfficeProbeRow
from vera_shared.office.dispatch.delivery import deliverable_offers
from vera_shared.office.ports.executor import ExecutorStatus, ProbeVerdict
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.enrollment import READY_TTL_S
from vera_shared.office.registry.passport import hold_not_ready, passport_missing
from vera_shared.office.registry.readiness import (
    answer_probe,
    expire_readiness,
    issue_probe,
    refresh_on_wait,
)
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.rows import (
    naive_at,
    readiness_of,
    record_of,
    store_readiness,
)
from vera_shared.room.lease_instances import LeaseIdentity, resolve_instance

PROBE_TTL = timedelta(seconds=60)
PROBE_RETRY_PAUSE = timedelta(seconds=10)
MAX_PROBES_PER_EPOCH = 5
READY_TTL = timedelta(seconds=READY_TTL_S)
_PROBED_STATES = frozenset({"enrolling", "offline"})


async def _locked(s: Any, principal: str, instance: str) -> tuple[LeaseIdentity, OfficeExecutorRow]:
    ident = await resolve_instance(s, principal, instance)
    if ident is None:
        raise ValueError("pass the instance handle from room_instance_hello")
    row = await repo.executor_for_update(s, ident.instance_id)
    if row is None:
        raise HelloRequired
    return ident, row


async def _next_probe(s: Any, row: OfficeExecutorRow, epoch: int,
                      now: datetime) -> dict[str, Any] | None:
    current = await repo.open_probe(s, row.executor_id, epoch)
    count, last_sent = await repo.probes_issued(s, row.executor_id, epoch)
    if count >= MAX_PROBES_PER_EPOCH:
        return None
    if last_sent is not None and naive_at(now) - last_sent < PROBE_RETRY_PAUSE:
        return None
    if current is not None:
        current.state = "expired"
        repo.add_event(s, row.executor_id, "probe_replaced", naive_at(now),
                       {"probe_id": current.probe_id})
    challenge = secrets.token_urlsafe(32)
    executor, record, probe = issue_probe(
        readiness_of(row), epoch, probe_id=f"pr_{secrets.token_hex(12)}",
        server_challenge=challenge, now=now, ttl=PROBE_TTL, current_probe=None)
    store_readiness(row, executor)
    s.add(OfficeProbeRow(probe_id=record.probe_id, executor_id=row.executor_id,
                         epoch=record.epoch, challenge_sha256=record.challenge_sha256,
                         state="sent", sent_at=naive_at(now),
                         expires_at=naive_at(record.expires_at)))
    repo.add_event(s, row.executor_id, "probe_issued", naive_at(now),
                   {"probe_id": record.probe_id, "attempt": count + 1})
    return {"probe_id": probe.probe_id, "challenge": probe.challenge,
            "expires_at": probe.expires_at.isoformat()}


async def office_wait(principal: str, instance: str) -> dict[str, Any]:
    """Не держит соединение (с E3 — длинный опрос). Оферы — только живому ready (E4)."""
    now = datetime.now(UTC)
    async with get_session() as s:
        ident, row = await _locked(s, principal, instance)
        before = row.status
        current = refresh_on_wait(readiness_of(row), ident.epoch, now, READY_TTL)
        store_readiness(row, current)
        if before == "ready" and current.status != "ready":
            repo.add_event(s, row.executor_id, "ready_expired", naive_at(now))
        # Решение владельца #13143: v3 без модели и аккаунта не ready и без проб/оферов.
        incomplete = await passport_missing(s, row)
        if incomplete:
            hold_not_ready(row)
        probe = (await _next_probe(s, row, ident.epoch, now)
                 if row.status in _PROBED_STATES and not incomplete else None)
        row.last_seen_at = naive_at(now)
        await s.flush()
        offers = (await deliverable_offers(s, row.executor_id, naive_at(now))
                  if row.status == "ready" else [])
        out = {"offers": offers, "probes": [probe] if probe else [], "cursor": str(ident.epoch),
               "status": row.status,
               "ready_until": current.ready_until.isoformat()
               if current.ready_until and not incomplete else None}
        if incomplete:
            out["passport_incomplete"] = True
        await s.commit()
    return out


def _digest(answer: str) -> str:
    return hashlib.sha256(answer.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ProbeReply:
    """Исход пробы (как при засчитывании) и текущая готовность — раздельно (room #8796)."""
    verdict: ProbeVerdict
    current_status: ExecutorStatus
    current_ready_until: datetime | None


def _current(row: OfficeExecutorRow, epoch: int,
             now: datetime) -> tuple[ExecutorStatus, datetime | None]:
    current = expire_readiness(readiness_of(row), now)
    ready = current.is_ready(now) and current.epoch == epoch
    return current.status, current.ready_until if ready else None


async def _replayed(s: Any, row: OfficeExecutorRow, probe: OfficeProbeRow, epoch: int,
                    answer: str, now: datetime) -> ProbeReply | None:
    """Повтор того же ответа: исход из журнала засчитывания, без записи и продления."""
    if not (probe.state == "passed" and probe.epoch == epoch
            and hmac.compare_digest(probe.challenge_sha256, _digest(answer))):
        return None
    passed = await repo.probe_event(s, row.executor_id, probe.probe_id, "probe_passed")
    granted = (passed.data or {}).get("ready_until") if passed is not None else None
    verdict = ProbeVerdict("ready", True, datetime.fromisoformat(granted) if granted else None)
    return ProbeReply(verdict, *_current(row, epoch, now))


async def office_probe_result(principal: str, instance: str, probe_id: str,
                              answer: str) -> ProbeReply:
    now = datetime.now(UTC)
    async with get_session() as s:
        ident, row = await _locked(s, principal, instance)
        probe = await repo.probe_for_update(s, probe_id)
        if probe is None or probe.executor_id != row.executor_id:
            raise ValueError("unknown probe")
        if await passport_missing(s, row):
            raise ValueError("passport incomplete: send model and provider_account (office_report)")
        replay = await _replayed(s, row, probe, ident.epoch, answer, now)
        if replay is not None:
            return replay
        active = await repo.open_probe(s, row.executor_id, ident.epoch)
        result = answer_probe(readiness_of(row), ident.epoch, record_of(probe),
                              active_probe_id=active.probe_id if active else None,
                              answer=answer, now=now, ready_ttl=READY_TTL)
        store_readiness(row, result.executor)
        if result.probe.state != probe.state:
            probe.state, probe.answered_at = result.probe.state, naive_at(now)
            granted = result.verdict.ready_until
            repo.add_event(s, row.executor_id, f"probe_{result.probe.state}", naive_at(now),
                           {"probe_id": probe.probe_id, "epoch": ident.epoch,
                            "ready_until": granted.isoformat() if granted else None})
        reply = ProbeReply(result.verdict, *_current(row, ident.epoch, now))
        await s.commit()
    return reply
