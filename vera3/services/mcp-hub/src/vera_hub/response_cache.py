"""Кеш ответов коннекторов на чтение (H2, T1 §18.3 п.4, слой «Ответы коннекторов»).

Флаг `HUB_RESPONSE_CACHE` (по умолчанию выключен). Кешируется только успешный ответ
инструмента, который сам объявил себя чтением (`annotations.readOnlyHint = true`), и
только у коннектора с `cache_ttl_s > 0`. Ключ — агент, коннектор, версия его настроек,
инструмент и аргументы: ответ одному агенту другому не отдаётся никогда (за хабом
внутренние коннекторы отвечают по имени агента), ответ одного коннектора — другому тоже.
Любой вызов не-чтения через хаб сбрасывает кеш своего коннектора у всех агентов.
Права агента проверяются до обращения к кешу, поэтому снятое право действует со
следующего вызова. Кеш живёт в памяти процесса хаба, наружу и в журнал не пишется.
"""
from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import Any

#: личные данные владельца и свои коннекторы Веры — не кешируются никогда
PRIVATE_PROJECTS = frozenset({"vera", "personal"})
MAX_ENTRIES = 512
MAX_ENTRY_BYTES = 256 * 1024
_ON = ("1", "on", "true", "yes")

Key = tuple[str, int, str, str, str]


def response_cache_on() -> bool:
    return os.environ.get("HUB_RESPONSE_CACHE", "off").strip().lower() in _ON


def read_only(tool: dict[str, Any] | None) -> bool:
    """Чтение — только по явной отметке инструмента; без отметки вызов считается записью."""
    notes = (tool or {}).get("annotations")
    return isinstance(notes, dict) and notes.get("readOnlyHint") is True


def cache_key(agent: str, upstream_id: int, version: datetime | None, tool: str,
              arguments: dict[str, Any]) -> Key | None:
    try:
        args = json.dumps(arguments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return None
    return agent, upstream_id, version.isoformat() if version else "", tool, args


class ResponseCache:
    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 limit: int = MAX_ENTRIES) -> None:
        self._clock, self._limit = clock, limit
        self._items: OrderedDict[Key, tuple[float, dict[str, Any]]] = OrderedDict()
        self._gens: dict[int, int] = {}

    def generation(self, upstream_id: int) -> int:
        """Номер поколения коннектора: растёт при каждой записи в него."""
        return self._gens.get(upstream_id, 0)

    def get(self, key: Key) -> dict[str, Any] | None:
        hit = self._items.get(key)
        if hit is None:
            return None
        if self._clock() >= hit[0]:
            del self._items[key]
            return None
        self._items.move_to_end(key)
        return hit[1]

    def put(self, key: Key, ttl_s: int, result: dict[str, Any], generation: int) -> bool:
        """Чтение, начатое до записи в тот же коннектор, в кеш не попадает."""
        if ttl_s <= 0 or result.get("isError") or generation != self.generation(key[1]):
            return False
        try:
            size = len(json.dumps(result, ensure_ascii=False))
        except (TypeError, ValueError):
            return False
        if size > MAX_ENTRY_BYTES:
            return False
        self._items[key] = (self._clock() + ttl_s, result)
        self._items.move_to_end(key)
        while len(self._items) > self._limit:
            self._items.popitem(last=False)
        return True

    def drop_upstream(self, upstream_id: int) -> int:
        """Запись в коннектор: его ответы у всех агентов больше не верны."""
        self._gens[upstream_id] = self.generation(upstream_id) + 1
        stale = [k for k in self._items if k[1] == upstream_id]
        for key in stale:
            del self._items[key]
        return len(stale)

    def __len__(self) -> int:
        return len(self._items)
