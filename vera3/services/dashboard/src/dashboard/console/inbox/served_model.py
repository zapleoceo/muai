"""Какая модель ответила: подтверждает только квитанция того же решения."""
from __future__ import annotations

from datetime import datetime, timedelta

#: Попытки решения пишутся в той же транзакции сразу после квитанции (на проде до 0,3 с).
#: Тихое перечитывание добавляет попытку через минуты и квитанцию не меняет.
RECEIPT_LAG = timedelta(seconds=5)


def confirmed_model(served: object, attempt_at: datetime | None, decided_at: datetime | None) -> str | None:
    """Модель из квитанции; None, если последняя попытка сделана уже после решения."""
    name = served.strip() if isinstance(served, str) else ""
    if not name or (attempt_at and decided_at and attempt_at > decided_at + RECEIPT_LAG):
        return None
    return name


def same_model(asked: str, served: str) -> bool:
    """Имя с поставщиком и без него — одна модель; у двух полных имён сверяется и поставщик."""
    a, b = asked.casefold(), served.casefold()
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)
