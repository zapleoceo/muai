"""Долго пустая заявка: исполнитель на связи, но карточек не получает, и без сообщения это не видно.

Свои прогоны и паузы — обычные причины, о них здесь не пишут. Счёт живёт в памяти, повтор после
перезапуска гасит номер сообщения."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.office.executors.broker_alerts import alert_id, post_alert

#: брокер ответил, что профиль закрыт: ждать его заявкой бессмысленно, она пустая
CLOSED = frozenset({"disabled", "not_allowed"})
#: брокер ответил, но брать нечего: место или проекты заняты либо не настроены
NO_ROOM = "no_room"
#: дольше выката брокера
REFUSED_AFTER = timedelta(minutes=15)
#: дольше одного прогона соседнего исполнителя (BrokerRunRequest.wall_timeout_s — час)
NO_ROOM_AFTER = timedelta(hours=2)
_WHY = {
    "disabled": "профиль исполнителя у брокера выключен",
    "not_allowed": "брокер не пускает ключ Офиса к профилю исполнителя",
    NO_ROOM: "у брокера нет свободного места или свободного проекта из списка Офиса",
}


class EmptyClaim:
    """Одна и та же причина без перерыва дольше срока — одно сообщение."""

    def __init__(self, principal: str) -> None:
        self._principal = principal
        self._why: str | None = None
        self._since: datetime | None = None
        self._told = False

    async def note(self, why: str | None, now: datetime) -> None:
        """why — код причины; None — заявка не пуста или пуста по обычной причине."""
        if why != self._why or self._since is None:
            self._why, self._since, self._told = why, now, False
        waited = now - self._since
        if why is None or self._told or waited < (
                NO_ROOM_AFTER if why == NO_ROOM else REFUSED_AFTER):
            return
        self._told = await post_alert(
            alert_id(f"claim-{why}", self._principal, now), self._principal,
            f"Исполнитель {self._principal} не получает карточек уже "
            f"{int(waited.total_seconds() // 60)} мин: "
            f"{_WHY.get(why, 'брокер не сообщает, есть ли свободное место')} (код {why}). "
            "Карточки ждут. Следующее сообщение будет, только если это пройдёт и повторится.")
