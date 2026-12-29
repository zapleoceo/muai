"""A check without a recipient leaves one reason on the card instead of repeated messages."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

COORDINATOR = "coordinator"
NOBODY = "nobody"
HOLDER = "holder"
PM = "pm"
#: Nobody else was asked. The first two are on older cards only.
QUIET = (COORDINATOR, NOBODY, HOLDER, PM)
DEPENDENCIES = "dependencies"
PRIVATE = "private"
REVIEWER = "reviewer"
WATCHED = "Исполнителя у карточки сейчас нет, следующую проверку проведёт PM на сервере."
REASONS = {
    DEPENDENCIES: "Срок ожидания истёк. Блокировка сохранена до завершения зависимостей.",
    PRIVATE: ("Личная карточка заблокирована. Снять блокировку может владелец либо Дуэт или DOT. "
              "Напоминания остановлены до изменения карточки."),
    PM: "Карточка заблокирована, автоматически вернуть её в очередь нельзя. Нужно решение по причине блокировки.",
    REVIEWER: "Срок ожидания истёк. Нет доступного проверяющего. Подбор продолжается.",
}
_PAUSE = timedelta(minutes=15)
# Scheduling state only. After a restart every waiting card is simply checked once more.
_quiet: dict[tuple[str, str], tuple[datetime | None, datetime]] = {}


def unchanged(prior: dict[str, Any], parked: str | None, state: str) -> bool:
    """The last recorded check already names this reason for this state."""
    return bool(parked and prior.get("parked") == parked and prior.get("state") == state)


def _seen(prior: dict[str, Any]) -> datetime | None:
    return max((at for at in (prior.get("at"), prior.get("checked")) if at), default=None)


def pause(room: str, key: str, mark: datetime | None, now: datetime) -> None:
    """Leave the card alone for a while, as long as the mark of the last check stays the same."""
    _quiet[room, key] = (mark, now + _PAUSE)


def paused(room: str, key: str, mark: datetime | None, now: datetime) -> bool:
    seen, until = _quiet.get((room, key), (None, now))
    return seen == mark and now < until


def rest(room: str, key: str, prior: dict[str, Any], now: datetime) -> None:
    if prior.get("parked") or prior.get("checked") or prior.get("release_review"):
        pause(room, key, _seen(prior), now)


def resting(room: str, key: str, prior: dict[str, Any], now: datetime) -> bool:
    """Any new event on the card ends the pause at once."""
    return paused(room, key, _seen(prior), now)
