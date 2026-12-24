"""Порт Executor: исполнитель-экземпляр со стороны Офиса.

office_hello → enrolling → probe → ready. Пробный вызов (Probe) — отдельная сущность:
без задачи, аренды, отчёта и зачёта SLA; отвечают на него office_probe_result. В ready
переводит только успешная серверная проверка пробы; office_wait продлевает ready_until
лишь живому ready, office_state не может выставить ready и не оживляет disabled.
office_accept — CAS по (offer_id, offer_epoch) в одной транзакции с проверкой актуальной
эпохи оферов задачи и отсутствия живой аренды; повтор того же accept тем же экземпляром
(потерян ACK) возвращает ту же аренду. executor_id совпадает с instance_id аренды
(room_lease_instances): права и tier выводит сервер из токена, clientInfo — подпись.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

LONG_POLL_MAX_S = 85
ExecutorStatus = Literal["enrolling", "ready", "busy", "sleeping", "quota", "offline",
                         "disabled"]
#: что исполнитель может сообщить о себе сам; ready/enrolling/disabled выставляет только сервер
SelfStatus = Literal["busy", "sleeping", "quota", "offline"]
QuotaState = Literal["ok", "low", "exhausted"]
#: disabled — исполнитель сейчас выключен или на паузе из-за сбоя сервера, причина временная
DeclineReason = Literal["busy", "quota", "disabled", "no_repo", "no_access", "probe_failed",
                        "other"]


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
    expires_at: datetime
    title: str | None = None


@dataclass(frozen=True)
class Probe:
    probe_id: str
    challenge: str
    expires_at: datetime


@dataclass(frozen=True)
class ProbeVerdict:
    status: ExecutorStatus
    passed: bool
    ready_until: datetime | None


@dataclass(frozen=True)
class WaitResult:
    offers: tuple[Offer, ...]
    probes: tuple[Probe, ...]
    cursor: str
    status: ExecutorStatus
    ready_until: datetime | None


@dataclass(frozen=True)
class Accepted:
    task_id: str
    fencing_token: int
    instance_id: str
    epoch: int
    # раскрываются только здесь, после подтверждённого accept: офер непрозрачен (#8939)
    project: str | None = None
    title: str | None = None


class OfferLost(RuntimeError):
    """CAS не прошёл: офер истёк/отозван/принят другим, эпоха оферов задачи сменилась
    или у задачи уже есть живая аренда."""


class NoQuota(OfferLost):
    """Подписка исполнителя не выдержит карточку (batch_quota.Why): офер не принят, карточка в очереди."""


class NotAllowed(PermissionError):
    """Переход статуса, который исполнитель не может сделать сам (ready, выход из disabled)."""


@runtime_checkable
class Executor(Protocol):
    async def office_hello(self, principal: str, hello: Hello) -> Enrolled: ...

    async def office_wait(self, principal: str, instance: str, cursor: str | None,
                          timeout_s: int = LONG_POLL_MAX_S) -> WaitResult: ...

    async def office_accept(self, principal: str, instance: str, offer_id: str,
                            offer_epoch: int) -> Accepted: ...

    async def office_decline(self, principal: str, instance: str, offer_id: str,
                             offer_epoch: int, reason: DeclineReason) -> None: ...

    async def office_probe_result(self, principal: str, instance: str, probe_id: str,
                                  answer: str) -> ProbeVerdict: ...

    async def office_state(self, principal: str, instance: str, status: SelfStatus,
                           quota_state: QuotaState,
                           quota_reset_at: datetime | None) -> ExecutorStatus: ...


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

    async def office_probe_result(self, principal: str, instance: str, probe_id: str,
                                  answer: str) -> ProbeVerdict:
        raise NotImplementedError("Executor probe lands in E1 (SOL B)")

    async def office_state(self, principal: str, instance: str, status: SelfStatus,
                           quota_state: QuotaState,
                           quota_reset_at: datetime | None) -> ExecutorStatus:
        raise NotImplementedError("Executor registry lands in E1 (SOL B)")
