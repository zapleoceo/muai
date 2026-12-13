"""Отказы реестра исполнителей, которые клиент обязан различать."""
from __future__ import annotations


class HelloRequired(ValueError):
    """Экземпляр есть, а исполнителя под ним ещё нет: сначала office_hello."""

    def __init__(self) -> None:
        super().__init__("call office_hello first")
