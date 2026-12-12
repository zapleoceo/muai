"""office_wait (в E1 — только пробы, без оферов) и office_probe_result поверх SOL B.

Проба доказывает живость экземпляра текущей эпохи, а не доступ к проекту (room #8791).
Сервер хранит лишь дайджест challenge, поэтому утерянный challenge не переотправляется:
после паузы открытая проба атомарно заменяется новой (старая → expired), не больше
MAX_PROBES_PER_EPOCH на эпоху. Повтор того же ответа на уже засчитанную пробу возвращает
сохранённый исход без записи и без продления окна; после истечения окна или смены эпохи
— текущий ready=false."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_registry import OfficeExecutorRow, OfficeProbeRow
from vera_shared.office.ports.executor import ProbeVerdict
from vera_shared.office.registry import registry_repo as repo
from vera_shared.office.registry.enrollment import READY_TTL_S
from vera_shared.office.registry.readiness import (
    answer_probe,
    expire_readiness,
    issue_probe,
    refresh_on_wait,
)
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
        raise ValueError("call office_hello first")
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
    """Не держит соединение: в E1 оферов нет, ждать нечего."""
    now = datetime.now(UTC)
    async with get_session() as s:
        ident, row = await _locked(s, principal, instance)
        before = row.status
        current = refresh_on_wait(readiness_of(row), ident.epoch, now, READY_TTL)
        store_readiness(row, current)
        if before == "ready" and current.status != "ready":
            repo.add_event(s, row.executor_id, "ready_expired", naive_at(now))
        probe = await _next_probe(s, row, ident.epoch, now) if row.status in _PROBED_STATES else None
        row.last_seen_at = naive_at(now)
        await s.flush()
        out = {"offers": [], "probes": [probe] if probe else [], "cursor": str(ident.epoch),
               "status": row.status,
               "ready_until": current.ready_until.isoformat() if current.ready_until else None}
        await s.commit()
    return out


def _digest(answer: str) -> str:
    return hashlib.sha256(answer.encode("utf-8")).hexdigest()


def _replayed(row: OfficeExecutorRow, probe: OfficeProbeRow, epoch: int, answer: str,
              now: datetime) -> ProbeVerdict | None:
    if not (probe.state == "passed" and probe.epoch == epoch
            and hmac.compare_digest(probe.challenge_sha256, _digest(answer))):
        return None
    current = expire_readiness(readiness_of(row), now)
    ready = current.is_ready(now) and current.epoch == epoch
    return ProbeVerdict(current.status, True, current.ready_until if ready else None)


async def office_probe_result(principal: str, instance: str, probe_id: str,
                              answer: str) -> ProbeVerdict:
    now = datetime.now(UTC)
    async with get_session() as s:
        ident, row = await _locked(s, principal, instance)
        probe = await repo.probe_for_update(s, probe_id)
        if probe is None or probe.executor_id != row.executor_id:
            raise ValueError("unknown probe")
        replay = _replayed(row, probe, ident.epoch, answer, now)
        if replay is not None:
            return replay
        active = await repo.open_probe(s, row.executor_id, ident.epoch)
        result = answer_probe(readiness_of(row), ident.epoch, record_of(probe),
                              active_probe_id=active.probe_id if active else None,
                              answer=answer, now=now, ready_ttl=READY_TTL)
        store_readiness(row, result.executor)
        if result.probe.state != probe.state:
            probe.state, probe.answered_at = result.probe.state, naive_at(now)
            repo.add_event(s, row.executor_id, f"probe_{result.probe.state}", naive_at(now),
                           {"probe_id": probe.probe_id})
        await s.commit()
    return result.verdict
