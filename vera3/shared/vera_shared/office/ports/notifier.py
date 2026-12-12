"""Порт Notifier: уведомление с квитанцией доставки; неуверенная отправка не повторяется."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

NoticeKind = Literal["status", "task_card", "closure", "escalation", "question"]
DeliveryState = Literal["delivered", "blocked", "uncertain"]


@dataclass(frozen=True)
class Notice:
    recipient: str
    kind: NoticeKind
    task_ref: str | None
    text: str
    idempotency_key: str


@dataclass(frozen=True)
class Receipt:
    state: DeliveryState
    channel: str
    provider_message_id: str | None
    blocker: str | None = None


@runtime_checkable
class Notifier(Protocol):
    """Повтор того же idempotency_key возвращает прежнюю квитанцию, а не шлёт второй раз."""

    async def notify(self, notice: Notice) -> Receipt: ...


class NotifierStub:
    async def notify(self, notice: Notice) -> Receipt:
        raise NotImplementedError("Telegram/room notifier adapters land in E6 (SOL C/P5)")
