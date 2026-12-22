"""Какая модель ответила: подтверждает только квитанция того же решения."""
from __future__ import annotations

from datetime import datetime, timedelta

#: Попытки решения пишутся в той же транзакции сразу после квитанции (на проде до 0,3 с).
#: Тихое перечитывание квитанцию не меняет, а его попытка ждёт нового ответа модели.
RECEIPT_LAG = timedelta(seconds=1)


def confirmed_model(served: object, attempt_at: datetime | None, decided_at: datetime | None) -> str | None:
    """Модель из квитанции; None, если попытка сделана после решения или связь по времени неизвестна."""
    name = served.strip() if isinstance(served, str) else ""
    if not name or attempt_at is None or decided_at is None or attempt_at > decided_at + RECEIPT_LAG:
        return None
    return name


def same_model(asked: str, served: str) -> bool:
    """Имя с поставщиком и без него — одна модель; у двух полных имён сверяется и поставщик."""
    a, b = asked.casefold(), served.casefold()
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)
