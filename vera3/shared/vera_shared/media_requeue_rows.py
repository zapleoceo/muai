"""Чтение событий и смена их пометок для ухода за очередью медиа (`media_requeue`).

Остальные части прохода ходят в базу только через `_rows` и `_retag`.
"""
from __future__ import annotations

from sqlalchemy import bindparam, select, text

from vera_shared.db.engine import allow_longer, get_session
from vera_shared.db.models import EventRow

#: Проход по тексту всех событий, дольше общего срока запроса.
SCAN_S = 300


async def _rows(sql: str, _expanding: tuple[str, ...] = (), **params) -> list[dict]:
    stmt = text(sql)
    if _expanding:
        stmt = stmt.bindparams(*(bindparam(n, expanding=True) for n in _expanding))
    async with get_session() as s:
        await allow_longer(s, statement_s=SCAN_S)
        return [dict(r) for r in (await s.execute(stmt, params)).mappings().all()]


async def _retag(ids: list[int], *, status: str, drop_keys: tuple[str, ...] = (),
                 set_meta: dict | None = None) -> int:
    """Сменить статус и метаданные пачке событий.

    Через ORM, а не UPDATE с `jsonb_build_object` и `id = ANY(...)`: те есть
    только в Postgres, а очередь и её уборка обязаны проверяться тестами на
    SQLite. Объёмы маленькие (очередь ≤ 800), так что цена нулевая.
    """
    if not ids:
        return 0
    async with get_session() as s:
        rows = (await s.execute(
            select(EventRow).where(
                EventRow.id.in_(ids),
                EventRow.source.in_(("telegram", "whatsapp")),
                EventRow.triage_status == ("done" if status == "media_pending" else "media_pending"),
            ).with_for_update(skip_locked=True))).scalars().all()
        for row in rows:
            meta = dict(row.metadata_ or {})
            for key in (*drop_keys, "media_lease_id"):   # бронь прежнего исполнителя кончилась
                meta.pop(key, None)
            meta.update(set_meta or {})
            row.metadata_ = meta          # присваиваем новый dict: мутацию ORM не видит
            row.triage_status = status
            row.triage_error = None
        return len(rows)
