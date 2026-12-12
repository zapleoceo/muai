"""Порт Executor: исполнитель-экземпляр со стороны Офиса.

office_hello → enrolling → probe → ready; office_wait — long-poll ≤85 с с курсором (не
heartbeat сам по себе: готовность держит короткий серверный TTL); office_accept — CAS по
offer_epoch, единственный путь получить аренду из офера; office_decline; office_state.
executor_id совпадает с instance_id аренды (room_lease_instances): права и tier выводит
сервер из токена, clientInfo — подпись.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

LONG_POLL_MAX_S = 85
ExecutorStatus = Literal["enrolling", "ready", "busy", "sleeping", "quota", "offline",
                         "disabled"]
QuotaState = Literal["ok", "low", "exhausted"]
DeclineReason = Literal["busy", "quota", "no_repo", "no_access", "probe_failed", "other"]


@dataclass(frozen=True)
class Hello:
    runtime: str
    machine: str
    account: str | None
    projects_available: tuple[str, ...]
    max_parallel: int = 1
    resume: str | None = None
    client_info: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Enrolled:
    executor_id: str
    instance: str
    epoch: int
    status: ExecutorStatus
    tier: str
    capabilities: tuple[str, ...]
    ready_ttl_s: int


@dataclass(frozen=True)
class Offer:
    offer_id: str
    offer_epoch: int
    task_id: str
    round: int
    probe: bool
    expires_at: datetime
    title: str | None = None


@dataclass(frozen=True)
class WaitResult:
    offers: tuple[Offer, ...]
    cursor: str
    ready_ttl_s: int


@dataclass(frozen=True)
class Accepted:
    task_id: str
    fencing_token: int
    instance_id: str
    epoch: int


class OfferLost(RuntimeError):
    """CAS не прошёл: офер истёк, отозван, принят другим или эпоха устарела."""


@runtime_checkable
class Executor(Protocol):
    async def office_hello(self, principal: str, hello: Hello) -> Enrolled: ...

    async def office_wait(self, principal: str, instance: str, cursor: str | None,
                          timeout_s: int = LONG_POLL_MAX_S) -> WaitResult: ...

    async def office_accept(self, principal: str, instance: str, offer_id: str,
                            offer_epoch: int) -> Accepted: ...

    async def office_decline(self, principal: str, instance: str, offer_id: str,
                             offer_epoch: int, reason: DeclineReason) -> None: ...

    async def office_state(self, principal: str, instance: str, status: ExecutorStatus,
                           quota_state: QuotaState,
                           quota_reset_at: datetime | None) -> None: ...


class ExecutorStub:
    async def office_hello(self, principal: str, hello: Hello) -> Enrolled:
        raise NotImplementedError("Executor registry lands in E1 (SOL B)")

    async def office_wait(self, principal: str, instance: str, cursor: str | None,
                          timeout_s: int = LONG_POLL_MAX_S) -> WaitResult:
        raise NotImplementedError("Executor long-poll lands in E1 (SOL B)")

    async def office_accept(self, principal: str, instance: str, offer_id: str,
                            offer_epoch: int) -> Accepted:
        raise NotImplementedError("dispatch CAS lands in E3/E4 (Opus A)")

    async def office_decline(self, principal: str, instance: str, offer_id: str,
                             offer_epoch: int, reason: DeclineReason) -> None:
        raise NotImplementedError("dispatch lands in E3/E4 (Opus A)")

    async def office_state(self, principal: str, instance: str, status: ExecutorStatus,
                           quota_state: QuotaState,
                           quota_reset_at: datetime | None) -> None:
        raise NotImplementedError("Executor registry lands in E1 (SOL B)")
