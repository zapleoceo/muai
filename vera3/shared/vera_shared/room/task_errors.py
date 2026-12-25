"""Отказы операций над задачами комнаты."""
from __future__ import annotations


class TaskNotFound(LookupError):
    def __init__(self, room: str, task_id: str) -> None:
        super().__init__(f"task {task_id!r} not found in room {room!r}")


class TaskBusy(RuntimeError):
    """Задачу держит другой агент с живой арендой."""


class StaleLease(RuntimeError):
    """Аренда не твоя, истекла или fencing_token устарел."""


class LateRefused(StaleLease):
    """Держатель прежний, но продолжить карточку сейчас нельзя: файлы заняты или владелец поставил паузу."""


class NoOpenRun(RuntimeError):
    """Конец работы без начала, записанного этим экземпляром под этой арендой."""


class PersonalCard(PermissionError):
    """Личную карточку видят и берут только владелец, Дуэт и DOT."""

    def __init__(self, task_id: str) -> None:
        super().__init__(f"Личный контур: карточку {task_id!r} видят и берут только Дуэт и DOT.")
