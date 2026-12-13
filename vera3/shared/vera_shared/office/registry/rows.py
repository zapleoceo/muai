"""Перевод строк реестра в чистые решения SOL B и обратно: aware UTC наружу, naive в БД."""
from __future__ import annotations

from datetime import UTC, datetime

from vera_shared.db.models_office_registry import OfficeExecutorRow, OfficeProbeRow
from vera_shared.office.dispatch.route_adapter import as_utc
from vera_shared.office.registry.readiness import ProbeRecord, Readiness


def naive(at: datetime | None) -> datetime | None:
    return at.astimezone(UTC).replace(tzinfo=None) if at is not None else None


def naive_at(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None)


def readiness_of(row: OfficeExecutorRow) -> Readiness:
    return Readiness(row.executor_id, row.epoch, row.status,  # type: ignore[arg-type]
                     as_utc(row.ready_until))


def store_readiness(row: OfficeExecutorRow, value: Readiness) -> bool:
    """True — статус или окно готовности изменились."""
    ready_until = naive(value.ready_until)
    changed = (row.status, row.epoch, row.ready_until) != (value.status, value.epoch, ready_until)
    row.status, row.epoch, row.ready_until = value.status, value.epoch, ready_until
    return changed


def record_of(row: OfficeProbeRow) -> ProbeRecord:
    expires_at = as_utc(row.expires_at)
    if expires_at is None:
        raise ValueError(f"probe {row.probe_id} has no expiry")
    return ProbeRecord(row.probe_id, row.executor_id, row.epoch, row.challenge_sha256,
                       expires_at, row.state)  # type: ignore[arg-type]
