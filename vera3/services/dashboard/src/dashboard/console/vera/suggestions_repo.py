"""Решение по предложению Веры: меняется только ещё не решённое, повторный клик ничего не перезаписывает."""
from __future__ import annotations

from sqlalchemy import text
from vera_shared.db.engine import get_session


async def suggestion_waits(suggestion_id: int) -> bool:
    async with get_session() as s:
        return (await s.execute(text("SELECT 1 FROM merge_suggestions WHERE id=:id AND status='pending'"),
                                {"id": suggestion_id})).first() is not None


async def decide_suggestion(suggestion_id: int, new: str) -> bool:
    """True — статус сменился на `new`; False — предложения нет или оно уже решено."""
    async with get_session() as s:
        result = await s.execute(
            text("UPDATE merge_suggestions SET status=:new WHERE id=:id AND status='pending'"),
            {"new": new, "id": suggestion_id})
        return bool(result.rowcount)
