"""Порт TaskSource: единственный вход задач в очередь.

Поля повторяют `office/intake.create_task` (055): первый адаптер — обёртка над ним."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

TrustClass = Literal["owner", "agent", "service", "external"]


@dataclass(frozen=True)
class TaskSubmission:
    client_task_id: str
    title: str
    body: str
    origin: dict[str, Any]
    trust_class: TrustClass
    result_recipient: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    attachments: tuple[dict[str, Any], ...] = ()
    project: str | None = None


@dataclass(frozen=True)
class Submitted:
    task_id: str
    created: bool
    payload_hash: str
    extra: dict[str, Any] = field(default_factory=dict)


class IdempotencyConflict(ValueError):
    """Тот же (principal, client_task_id) пришёл с другим содержимым."""


@runtime_checkable
class TaskSource(Protocol):
    """Повтор (principal, client_task_id) с тем же payload_hash возвращает ту же задачу."""

    async def submit(self, principal: str, submission: TaskSubmission) -> Submitted: ...


class TaskSourceStub:
    async def submit(self, principal: str, submission: TaskSubmission) -> Submitted:
        raise NotImplementedError("TaskSource adapter lands in E1+ (HTTP, MCP, panel)")
