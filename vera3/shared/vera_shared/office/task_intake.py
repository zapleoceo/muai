"""Единая точка приёма задач Офиса (T1 §14): все каналы создают карточку только здесь.

Каналы (Duet/Dot, сессии Claude/Codex, Telegram-чат задач, пульт, диспетчер входящих)
вызывают `submit`. `origin` сохраняется для справки и в маршрут не попадает: `route_for`
не принимает ни origin, ни принципала, ни получателя результата. Одинаковый вход с разным
каналом даёт одинаковую карточку (кроме ссылки-источника) и одинаковый маршрут.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.dispatcher_names import DISPATCHER
from vera_shared.office.intake_common import auto_pickup
from vera_shared.office.intake_create import create_task
from vera_shared.room.task_fields import ASSIGNED as ASSIGNED

#: Первичный разбор: общий выбор исполнителя (T1 §6.3) подхватывает карточку отсюда.
TRIAGE = DISPATCHER
MANUAL = "Автоподбор внешних задач отключён, требуется разбор диспетчером"


@dataclass(frozen=True)
class Route:
    responsible: str
    auto_pickup: bool
    waiting_reason: str | None


def route_for(assignee: str | None = None) -> Route:
    """Маршрут зависит только от содержимого (назначенный исполнитель) и настройки Офиса."""
    if assignee:
        return Route(assignee, False, ASSIGNED)
    pickup = auto_pickup()
    return Route(TRIAGE, pickup, None if pickup else MANUAL)


async def submit(principal: OfficePrincipal, *, key: str, title: str, body: str,
                 origin: dict[str, Any], result_recipient: dict[str, Any],
                 task_id: str | None = None, priority: int | None = None,
                 assignee: str | None = None, suggested: str | None = None,
                 refs: list[dict[str, str]] | None = None,
                 causation_id: str | None = None, context: dict[str, Any] | None = None,
                 attachments: list[dict[str, Any]] | None = None,
                 event_id: int | None = None) -> dict[str, Any]:
    """Создать карточку (идемпотентно по `(принципал, key)`); повтор — та же карточка.

    event_id: входящее, из которого карточка; просьба владельца ложится в неё той же транзакцией."""
    return await create_task(
        principal, key, title, body, origin, result_recipient, causation_id, context,
        attachments, task_id=task_id, priority=priority, assignee=assignee,
        suggested=suggested, refs=refs, event_id=event_id)
