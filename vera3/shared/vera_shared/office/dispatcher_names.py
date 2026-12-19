"""Имя диспетчера первичного разбора (X1): одно место вместо зашитого `Acer_Dispatcher`.

Новые записи пишутся под `DISPATCHER`. Прежнее имя остаётся в `LEGACY_DISPATCHER`: карточки,
уже созданные под ним, и внешние вызывающие продолжают работать (доставка и разбор узнают оба)."""
from __future__ import annotations

DISPATCHER = "Server_Dispatcher"
LEGACY_DISPATCHER = "Acer_Dispatcher"
DISPATCHERS = frozenset({DISPATCHER, LEGACY_DISPATCHER})
