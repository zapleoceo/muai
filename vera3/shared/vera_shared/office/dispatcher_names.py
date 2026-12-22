"""Имя диспетчера первичного разбора (X1): одно место вместо зашитого `Acer_Dispatcher`.

Новые записи пишутся под `DISPATCHER`: по умолчанию прежнее имя, пока Сервер-диспетчер D1 не
включён; на шаге 2 вместе с переключением D1 задаётся DISPATCHER_NAME=Server_Dispatcher.
Оба имени принимаются всегда (`DISPATCHERS`): доставка и старые карточки работают."""
from __future__ import annotations

import os

LEGACY_DISPATCHER = "Acer_Dispatcher"
SERVER_DISPATCHER = "Server_Dispatcher"
DISPATCHERS = frozenset({LEGACY_DISPATCHER, SERVER_DISPATCHER})
_chosen = os.environ.get("DISPATCHER_NAME", LEGACY_DISPATCHER)
DISPATCHER = _chosen if _chosen in DISPATCHERS else LEGACY_DISPATCHER
