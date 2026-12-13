"""Род автора события задачи (миграция 079): human | agent | service | test.

Явный `source_kind` в `record_event` побеждает. Без него берётся род автора текущего
запроса: его ставит `writing_as` (MCP-middleware по токену, диспетчер, сторож). NULL в
журнале — строка до 079 или писатель вне такого контекста; для них пульт держит
запасную проверку по имени.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

HUMAN, AGENT, SERVICE, TEST = "human", "agent", "service", "test"
SOURCE_KINDS = (HUMAN, AGENT, SERVICE, TEST)
NOT_EXECUTOR_KINDS = frozenset({SERVICE, TEST})

_current: ContextVar[str | None] = ContextVar("room_source_kind", default=None)


def check_source_kind(kind: str) -> str:
    if kind not in SOURCE_KINDS:
        raise ValueError(f"unknown source kind {kind!r}; expected one of {SOURCE_KINDS}")
    return kind


def current_source_kind() -> str | None:
    return _current.get()


@contextmanager
def writing_as(kind: str) -> Iterator[None]:
    token = _current.set(check_source_kind(kind))
    try:
        yield
    finally:
        _current.reset(token)
