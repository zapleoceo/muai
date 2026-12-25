"""Сроки и правила отправки владельцу, общие для итога, уведомления и вопроса Офиса.

Telegram Bot API не идемпотентен и не даёт прочитать чат. Точный отказ повторяется с растущей
паузой. Неясный исход сначала сверяется с чатом (`chat_echo`), затем повторяется один раз
с пометкой `REPEAT_NOTE`: редкий дубль с честной пометкой лучше молчания.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

#: Готовое раньше этого срока задним числом не рассылается: ночной простой переживём, старое не хлынет.
MAX_RESULT_AGE = timedelta(hours=24)
#: Пауза перед единственным повтором: за неё запись о дошедшем сообщении успевает попасть в события.
REPEAT_AFTER = timedelta(seconds=60)
#: Заявка без исхода дольше этого — процесс упал посреди отправки.
CLAIM_TIMEOUT = timedelta(minutes=5)
REPEAT_NOTE = "Повтор, если уже видели: "
RETRY_BASE_S, RETRY_CAP_S = 30, 3600


def retry_delay(error: BaseException | None, tries: int) -> timedelta:
    """Пауза после точного отказа: 30 с, минута, две… до часа, но не меньше просьбы Telegram."""
    asked = getattr(error, "retry_after", 0) or 0
    return timedelta(seconds=max(asked, min(RETRY_CAP_S, RETRY_BASE_S * 2 ** min(max(tries - 1, 0), 10))))


def stamp(raw: object) -> datetime | None:
    """Время из JSON → naive UTC; мусор и пустое — None."""
    try:
        at = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    return at.astimezone(UTC).replace(tzinfo=None) if at is not None and at.tzinfo else at


def due(raw: object, now: datetime) -> bool:
    at = stamp(raw)
    return at is not None and at <= now
