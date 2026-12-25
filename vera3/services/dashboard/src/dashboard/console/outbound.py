"""Сбой обращения пульта наружу — одна строка журнала вместо молчаливого «неизвестно».

В строке: служба (и действие), вид ошибки, код ответа и длительность. Текст исключения, тело
ответа, адрес с параметрами, путь сокета и токены туда не попадают: в них бывают ключи, почта
и сообщения. Ответ экрану не меняется: помощник только пишет и пропускает сбой дальше.

Пульт опрашивает сводки каждые несколько секунд, и упавшая служба забила бы журнал одной и той
же строкой. Поэтому одинаковый сбой (тот же журнал, служба, вид и код) пишется первым разом,
затем не чаще раза в `REPEAT_EVERY_S`; в поле `repeats` — сколько таких же сбоев пропущено.
Образец — `dashboard/source_state.py`: сбой одного источника не роняет экран и виден в журнале.
"""
from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, TypeVar

import httpx

log = logging.getLogger(__name__)
#: Как часто повторять в журнале один и тот же сбой.
REPEAT_EVERY_S = 300.0
#: Предел памяти о сбоях. Ключи задаёт код, а не данные, так что это лишь страховка.
_KEEP = 1000
_MARK = "_outbound_noted"
_clock = time.monotonic
#: (журнал, событие, служба, вид, код) → (когда записан, сколько повторов пропущено)
_seen: dict[tuple[str, str, str, str, str], tuple[float, int]] = {}
Failure = TypeVar("Failure", bound=BaseException)


def now() -> float:
    """Отметка начала обращения для поля `ms`."""
    return _clock()


def forget() -> None:
    """Забыть записанные сбои: следующий снова пишется сразу. Для тестов и перезапуска."""
    _seen.clear()


def note(event: str, *, error: str, status: int | str | None = None, started: float | None = None,
         logger: logging.Logger | None = None, **where: Any) -> bool:
    """Записать сбой. `where` — служба и действие по порядку (`tool="overview"`), только имена из кода.

    → `True`, если строка записана, `False`, если это свёрнутый повтор."""
    logger = logger or log
    labels = " ".join(f"{key}={value}" for key, value in where.items())
    shown = "-" if status is None else str(status)
    key = (logger.name, event, labels, error, shown)
    moment = _clock()
    last = _seen.get(key)
    if last is not None and moment - last[0] < REPEAT_EVERY_S:
        _seen[key] = (last[0], last[1] + 1)
        return False
    if last is None and len(_seen) >= _KEEP:
        _seen.clear()
    _seen[key] = (moment, 0)
    ms = "-" if started is None else str(max(0, round((moment - started) * 1000)))
    logger.warning("%s error=%s status=%s ms=%s repeats=%s", f"{event} {labels}".rstrip(),
                   error, shown, ms, last[1] if last else 0)
    return True


def _status(exc: BaseException) -> int | None:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


def noted(exc: Failure) -> Failure:
    """Пометить исключение записанным: внешние `failed` и `watch` его не повторят."""
    setattr(exc, _MARK, True)
    return exc


def failed(event: str, exc: BaseException, *, started: float | None = None,
           logger: logging.Logger | None = None, **where: Any) -> None:
    """Записать сбой по исключению: вид — имя класса, код — из ответа, если он был. Без текста."""
    if getattr(exc, _MARK, False):
        return
    note(event, error=type(exc).__name__, status=_status(exc), started=started, logger=logger, **where)
    noted(exc)


@asynccontextmanager
async def watch(event: str, *, logger: logging.Logger | None = None, **where: Any) -> AsyncIterator[None]:
    """Обращение наружу внутри блока: сбой пишется в журнал и идёт дальше без изменений."""
    started = now()
    try:
        yield
    except Exception as exc:
        failed(event, exc, started=started, logger=logger, **where)
        raise
