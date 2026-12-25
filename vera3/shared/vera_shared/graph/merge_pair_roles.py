"""Слияние и роли пар, выведенные моделью (`pair_role_*`, миграция 045).

Сами они не вернутся: фоновый вывод по умолчанию выключен и стоит денег. Поэтому строки удаляемой
сущности идут в отчёт, и `unmerge` их вставит. Цитаты и пояснения в отчёт не попадают: журнал
`mcp_audit` открыт роли `vera_ro`, а эти таблицы ей закрыты. Пустой `evidence_hash` заставит
следующий прогон пары собрать их заново. `pair_stats` не пишется: он пересобирается целиком по
расписанию (`pair_stats.refresh_pair_stats`).
"""
from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models_pair_roles import PairRoleInferenceRow, PairRoleRunRow
from vera_shared.graph.merge_report import Recorder

_HIDDEN = {PairRoleInferenceRow: {"rationale": "", "quotes": [], "evidence_hash": ""},
           PairRoleRunRow: {"summary": "", "evidence_hash": ""}}


async def drop_pair_roles(s: AsyncSession, rec: Recorder, _keep_id: int,
                          drop_ids: list[int]) -> None:
    for model, hidden in _HIDDEN.items():
        for row in (await s.execute(select(model).where(or_(
                model.entity_a.in_(drop_ids), model.entity_b.in_(drop_ids))))).scalars().all():
            rec.deleted(row, hidden)
            await s.delete(row)
    await s.flush()
