"""Кеш результатов Веры (H2, T1 §18.3 п.4, слой «Результаты Веры»), флаг `CONTEXT_CACHE`.

По умолчанию выключен: тогда `/context/*` и вектор запроса считаются как раньше.
- `/context/event` — по ключу «событие + сколько сообщений до него + отметка последнего
  видимого события чата» на 5 минут: новое или дозагруженное сообщение чата даёт новый ключ.
- `/context/transaction` — по всем полям запроса и отметке последнего события базы, 5 минут.
- Вектор запроса — по тексту запроса, сутки.
Ответ с `degraded` не кешируется. Перед выдачей из кеша проверяется, не скрыл ли владелец
одно из событий ответа: если скрыл, ответ считается заново. Кеш живёт в памяти процесса
`brain-search`: в базу и логи не пишется. Данные здесь только владельца; вызывающие
(диспетчер, финансист) ходят по одному внутреннему секрету, и ключ от вызывающего не зависит.
"""
from __future__ import annotations

import os
import time
from collections import OrderedDict
from collections.abc import Callable, Hashable
from typing import Generic, TypeVar

V = TypeVar("V")
CONTEXT_TTL_S = 300.0
VECTOR_TTL_S = 86400.0
_ON = ("1", "on", "true", "yes")


def context_cache_on() -> bool:
    return os.environ.get("CONTEXT_CACHE", "off").strip().lower() in _ON


class TtlCache(Generic[V]):
    def __init__(self, ttl_s: float, limit: int,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl, self._limit, self._clock = ttl_s, limit, clock
        self._items: OrderedDict[Hashable, tuple[float, V]] = OrderedDict()

    def get(self, key: Hashable) -> V | None:
        hit = self._items.get(key)
        if hit is None:
            return None
        if self._clock() >= hit[0]:
            del self._items[key]
            return None
        self._items.move_to_end(key)
        return hit[1]

    def put(self, key: Hashable, value: V) -> None:
        self._items[key] = (self._clock() + self._ttl, value)
        self._items.move_to_end(key)
        while len(self._items) > self._limit:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()
