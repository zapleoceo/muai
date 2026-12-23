"""Доступ слоя знаний: наследуется от источников и проверяется при каждой сборке и выдаче.

База одна, физического разделения нет, поэтому фильтр закрыт по умолчанию: неизвестный,
выключенный или отозванный источник, событие без отметки «личное/рабочее» и незнакомый
читатель — отказ. Факт или страница из нескольких источников видны, только если видны все.
Доступ этот модуль не расширяет: он лишь сужает то, что уже разрешено источником.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

from vera_shared.room.personal import private_recipient

T = TypeVar("T")


class Reader(StrEnum):
    OWNER = "owner"
    PERSONAL_AGENT = "personal_agent"
    WORK = "work"
    DEVELOPER = "developer"
    UNKNOWN = "unknown"


WORK_CONTOURS = frozenset({"itstep", "jira"})


@dataclass(frozen=True)
class SourceScope:
    source: str
    account: str
    enabled: bool
    revoked: bool = False
    contour: str | None = None


@dataclass(frozen=True)
class Origin:
    """Откуда утверждение: источник, аккаунт, отметка «личное» (None — не решено) и синтетика."""
    source: str
    account: str | None
    personal: bool | None
    synthetic: bool = False


def reader_of(principal: str, session: str | None, *, owner: bool = False, work: bool = False,
              developer: bool = False) -> Reader:
    """Роль читателя — из уже проверенной сессии; здесь права не выдаются."""
    if owner:
        return Reader.OWNER
    if private_recipient(principal, session):
        return Reader.PERSONAL_AGENT
    if work:
        return Reader.WORK
    return Reader.DEVELOPER if developer else Reader.UNKNOWN


def origin_allowed(origin: Origin, reader: Reader, registry: Mapping[tuple[str, str], SourceScope]) -> bool:
    if reader is Reader.DEVELOPER:
        return origin.synthetic
    if origin.synthetic:
        return False
    scope = registry.get((origin.source, origin.account or ""))
    if scope is None or not scope.enabled or scope.revoked:
        return False
    if reader in (Reader.OWNER, Reader.PERSONAL_AGENT):
        return True
    if reader is Reader.WORK:
        return origin.personal is False and scope.contour in WORK_CONTOURS
    return False


def all_allowed(origins: Iterable[Origin], reader: Reader,
                registry: Mapping[tuple[str, str], SourceScope]) -> bool:
    """Нет происхождения — нечем доказать право, отказ."""
    found = list(origins)
    return bool(found) and all(origin_allowed(o, reader, registry) for o in found)


def filter_visible(items: Iterable[T], origins_of: Callable[[T], Iterable[Origin]], reader: Reader,
            registry: Mapping[tuple[str, str], SourceScope]) -> list[T]:
    """Фильтр до сборки страницы и до выдачи ответа: одно правило на обе точки."""
    return [item for item in items if all_allowed(origins_of(item), reader, registry)]
