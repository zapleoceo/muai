"""Имя и переключатель диспетчера первичного разбора (X1, шаг 2).

Одна настройка `DISPATCHER_MODE` (общая с D1: off | shadow | live) решает всё сразу, поэтому
имя и режим не расходятся. Сервер-диспетчер «действующий» (`new_active`) только если режим
`live` И его пульс свежий; тогда новые записи идут под `Server_Dispatcher`, а старый
30-секундный цикл уступает. Нет пульса или режим другой — всё как прежде: старый цикл
работает, имя прежнее. Так не бывает окна «оба выключены»; оба пишут не дольше одного такта
старого цикла (он проверяет условие перед каждым тактом).
Оба имени принимаются всегда (`DISPATCHERS`): доставка и старые карточки не ломаются."""
from __future__ import annotations

import os
from collections.abc import Callable

LEGACY_DISPATCHER = "Acer_Dispatcher"
SERVER_DISPATCHER = "Server_Dispatcher"
DISPATCHERS = frozenset({LEGACY_DISPATCHER, SERVER_DISPATCHER})
FRESH_PULSE_S = 60.0

#: возраст пульса службы в секундах или None; подключается, когда D1 начнёт писать пульс в БД
def _no_pulse() -> float | None:
    return None


pulse_age: Callable[[], float | None] = _no_pulse


def mode() -> str:
    return (os.environ.get("DISPATCHER_MODE") or "off").strip().lower()


def new_active(age: float | None = None, *, current: str | None = None) -> bool:
    age = pulse_age() if age is None else age
    return (current or mode()) == "live" and age is not None and 0 <= age <= FRESH_PULSE_S


def dispatcher_name() -> str:
    return SERVER_DISPATCHER if new_active() else LEGACY_DISPATCHER


def legacy_may_run() -> bool:
    return not new_active()
