"""Итог не ждёт счёт без свежих данных: в него входит последний подтверждённый остаток, а без единого остатка — ноль."""
from __future__ import annotations


def forward(account: dict) -> dict:
    """Копия счёта для расчёта итога; линия самого счёта и разрывы внутри истории остаются как есть."""
    values, estimated = list(account["values"]), list(account["estimated"])
    known = [i for i, v in enumerate(values) if v is not None and not estimated[i]]
    start, value = (known[-1] + 1, values[known[-1]]) if known else (0, "0")
    tail = len(values) - start
    return {**account, "values": values[:start] + [value] * tail, "estimated": estimated[:start] + [False] * tail}
