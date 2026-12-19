"""Решение по предложению Веры: меняется только ещё не решённое, повторный клик ничего не перезаписывает."""
from __future__ import annotations

from sqlalchemy import text
from vera_shared.db.engine import get_session


async def decide_suggestion(suggestion_id: int, new: str, expected: str = "pending") -> bool:
    """True — статус сменился с `expected` на `new`; False — предложения нет или оно уже решено."""
    async with get_session() as s:
        result = await s.execute(
            text("UPDATE merge_suggestions SET status=:new WHERE id=:id AND status=:expected"),
            {"new": new, "id": suggestion_id, "expected": expected})
        return bool(result.rowcount)
