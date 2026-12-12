"""Порт ModelGateway: модели только через брокер; ядро не знает провайдеров."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

Priority = Literal["interactive", "batch"]


@dataclass(frozen=True)
class Completion:
    request: dict[str, Any]
    priority: Priority
    deadline_s: int
    json_schema: dict[str, Any] | None = None
    label: str | None = None


@dataclass(frozen=True)
class Completed:
    output: Any
    model: str
    job_id: str


@dataclass(frozen=True)
class QuotaWait:
    retry_at: datetime | None
    reason: str


@dataclass(frozen=True)
class Failed:
    reason: str
    retryable: bool


@dataclass(frozen=True)
class ModelInfo:
    model: str
    subscription: bool
    lanes: tuple[Priority, ...]
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ModelGateway(Protocol):
    """Платного фолбэка нет: при исчерпании квоты — QuotaWait, а не другой провайдер."""

    async def complete(self, model: str, completion: Completion,
                       ) -> Completed | QuotaWait | Failed: ...

    async def catalog(self) -> tuple[ModelInfo, ...]: ...

    async def quota(self) -> dict[str, dict[str, Any]]: ...


class ModelGatewayStub:
    async def complete(self, model: str, completion: Completion,
                       ) -> Completed | QuotaWait | Failed:
        raise NotImplementedError("AIbroker adapter lands with B1 (SOL A)")

    async def catalog(self) -> tuple[ModelInfo, ...]:
        raise NotImplementedError("AIbroker adapter lands with B1 (SOL A)")

    async def quota(self) -> dict[str, dict[str, Any]]:
        raise NotImplementedError("AIbroker adapter lands with B1 (SOL A)")
