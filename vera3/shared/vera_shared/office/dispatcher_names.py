"""Имя диспетчера первичного разбора (X1): одно место вместо зашитого `Acer_Dispatcher`.

Новые записи пишутся под `DISPATCHER`: по умолчанию прежнее имя, пока Сервер-диспетчер D1 не
включён; на шаге 2 вместе с переключением D1 задаётся DISPATCHER_NAME=Server_Dispatcher.
Оба имени принимаются всегда (`DISPATCHERS`): доставка и старые карточки работают."""
from __future__ import annotations

from vera_shared import flags

LEGACY_DISPATCHER = "Acer_Dispatcher"
SERVER_DISPATCHER = "Server_Dispatcher"
DISPATCHERS = frozenset({LEGACY_DISPATCHER, SERVER_DISPATCHER})
DISPATCHER = flags.mode("DISPATCHER_NAME")
