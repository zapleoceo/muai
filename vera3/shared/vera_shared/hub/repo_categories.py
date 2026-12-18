"""Репозиторий категорий хаба (миграция 102): категория добавляется из пульта без выката."""
from __future__ import annotations

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubCategoryRow
from vera_shared.hub.names import HubNameError, valid_category

MAX_TITLE = 64


async def list_categories() -> list[HubCategoryRow]:
    async with get_session() as session:
        rows = await session.execute(
            select(HubCategoryRow).order_by(HubCategoryRow.sort, HubCategoryRow.id))
        return list(rows.scalars())


async def save_category(category_id: str, title: str, sort: int = 100) -> None:
    """Создать или переименовать; id — постоянный ключ, на него ссылаются коннекторы."""
    title = (title or "").strip()
    if not valid_category(category_id):
        raise HubNameError("category: 2-16 chars, a-z and digits, starts with a letter")
    if not title or len(title) > MAX_TITLE:
        raise HubNameError(f"category title: 1..{MAX_TITLE} chars")
    async with get_session() as session:
        row = await session.get(HubCategoryRow, category_id)
        if row is None:
            session.add(HubCategoryRow(id=category_id, title=title, sort=sort))
        else:
            row.title, row.sort = title, sort
        await session.commit()
