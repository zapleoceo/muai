"""Pure Office E1 readiness rules. No work offers, leases, or notices.

An adapter authenticates and locks the current executor and probe rows, maps
database UTC values to aware UTC datetimes, then persists the returned values in
the same transaction. The request epoch must come from that verified instance.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from typing import Literal

from vera_shared.office.ports.executor import ExecutorStatus, NotAllowed, Probe, ProbeVerdict

ProbeState = Literal["sent", "passed", "failed", "expired"]
_SELF_STATES = frozenset({"busy", "sleeping", "quota", "offline"})


@dataclass(frozen=True, slots=True)
class Readiness:
    executor_id: str
    epoch: int
    status: ExecutorStatus = "enrolling"
    ready_until: datetime | None = None

    def is_ready(self, now: datetime) -> bool:
        return self.status == "ready" and self.ready_until is not None and now < self.ready_until


@dataclass(frozen=True, slots=True)
class ProbeRecord:
    probe_id: str
    executor_id: str
    epoch: int
    challenge_sha256: str
    expires_at: datetime
    state: ProbeState = "sent"


@dataclass(frozen=True, slots=True)
class Answer:
    executor: Readiness
    probe: ProbeRecord
    verdict: ProbeVerdict


def _check_epoch(executor: Readiness, request_epoch: int) -> None:
    if request_epoch != executor.epoch:
        raise NotAllowed("stale executor epoch")


def _deadline(now: datetime, ttl: timedelta) -> datetime:
    if now.utcoffset() is None or ttl <= timedelta(0):
        raise ValueError("an aware clock and positive TTL are required")
    return now + ttl


def expire_readiness(executor: Readiness, now: datetime) -> Readiness:
    """Fail closed also if a persisted `ready` row lacks its deadline."""
    if executor.status == "ready" and not executor.is_ready(now):
        return replace(executor, status="offline", ready_until=None)
    return executor


def refresh_on_wait(
    executor: Readiness, request_epoch: int, now: datetime, ttl: timedelta,
) -> Readiness:
    """Refresh only an already live, authenticated readiness window."""
    _check_epoch(executor, request_epoch)
    current = expire_readiness(executor, now)
    if not current.is_ready(now):
        return current
    deadline = _deadline(now, ttl)
    # A concurrent/retried poll must not shorten a valid window.
    if current.ready_until is not None and deadline <= current.ready_until:
        return current
    return replace(current, ready_until=deadline)


def self_report(executor: Readiness, request_epoch: int, status: ExecutorStatus) -> Readiness:
    _check_epoch(executor, request_epoch)
    if executor.status == "disabled" or status not in _SELF_STATES:
        raise NotAllowed("status is not controlled by the executor")
    return replace(executor, status=status, ready_until=None)


def reconnect(executor: Readiness, new_epoch: int) -> Readiness:
    """Called only after the server has advanced the instance epoch."""
    if new_epoch <= executor.epoch:
        raise NotAllowed("reconnect requires a new verified epoch")
    status: ExecutorStatus = "disabled" if executor.status == "disabled" else "enrolling"
    return replace(executor, epoch=new_epoch, status=status, ready_until=None)


def _challenge_digest(challenge: str) -> str:
    return sha256(challenge.encode("utf-8")).hexdigest()


def issue_probe(
    executor: Readiness,
    request_epoch: int,
    *,
    probe_id: str,
    server_challenge: str,
    now: datetime,
    ttl: timedelta,
    current_probe: ProbeRecord | None,
) -> tuple[Readiness, ProbeRecord, Probe]:
    """Start enrollment; caller supplies a unique ID and unpredictable challenge.

    The adapter must find the authoritative, outstanding probe under the executor
    row lock. The server stores only the digest, not the challenge in plaintext.
    """
    _check_epoch(executor, request_epoch)
    executor = expire_readiness(executor, now)
    if executor.status in {"disabled", "ready"}:
        raise NotAllowed("cannot probe this executor state")
    if current_probe is not None and (
        current_probe.executor_id == executor.executor_id
        and current_probe.epoch == executor.epoch
        and current_probe.state == "sent"
        and now < current_probe.expires_at
    ):
        raise NotAllowed("a live probe already exists")
    if not probe_id or not server_challenge:
        raise ValueError("probe ID and server challenge are required")
    expires_at = _deadline(now, ttl)
    record = ProbeRecord(
        probe_id, executor.executor_id, executor.epoch,
        _challenge_digest(server_challenge), expires_at,
    )
    enrolling = replace(executor, status="enrolling", ready_until=None)
    return enrolling, record, Probe(probe_id, server_challenge, expires_at)


def answer_probe(
    executor: Readiness,
    request_epoch: int,
    probe: ProbeRecord,
    *,
    active_probe_id: str | None,
    answer: str,
    now: datetime,
    ready_ttl: timedelta,
) -> Answer:
    """Consume a current probe once and return the E0 port's verdict shape.

    Repeated/stale/unsolicited answers are not new passing probes and never renew
    readiness. The adapter supplies the authoritative active probe ID, not a
    caller-selected one.
    """
    _check_epoch(executor, request_epoch)
    executor = expire_readiness(executor, now)
    if (
        executor.status != "enrolling"
        or probe.probe_id != active_probe_id
        or probe.executor_id != executor.executor_id
        or probe.epoch != executor.epoch
        or probe.state != "sent"
    ):
        return Answer(executor, probe, ProbeVerdict(executor.status, False, executor.ready_until))

    if now >= probe.expires_at:
        return Answer(executor, replace(probe, state="expired"), ProbeVerdict("enrolling", False, None))
    if not compare_digest(probe.challenge_sha256, _challenge_digest(answer)):
        return Answer(executor, replace(probe, state="failed"), ProbeVerdict("enrolling", False, None))

    ready_until = _deadline(now, ready_ttl)
    ready = replace(executor, status="ready", ready_until=ready_until)
    return Answer(ready, replace(probe, state="passed"), ProbeVerdict("ready", True, ready_until))
