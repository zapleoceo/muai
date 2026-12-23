"""Расписание раундов: офер №1 на 0 с, №2 на 5 с, №3 (или Dot) на 10 с, №4 на 15 с —
серверный исполнитель и уведомление. Чистые функции, время передаётся явно."""
from __future__ import annotations

from datetime import datetime, timedelta

ROUND_OFFSETS_S = (0, 5, 10, 15)
LAST_ROUND = len(ROUND_OFFSETS_S)


def due_at(start: datetime, round_no: int) -> datetime:
    if not 1 <= round_no <= LAST_ROUND:
        raise ValueError(f"round must be 1..{LAST_ROUND}")
    return start + timedelta(seconds=ROUND_OFFSETS_S[round_no - 1])


def due_rounds(start: datetime, now: datetime, recorded: set[int]) -> list[int]:
    """Наступившие и ещё не записанные раунды по возрастанию."""
    elapsed = (now - start).total_seconds()
    return [i + 1 for i, offset in enumerate(ROUND_OFFSETS_S)
            if elapsed >= offset and i + 1 not in recorded]
