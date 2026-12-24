"""Потери журнала `knowledge_changes`: триггер не смог записать номер события, но само событие сохранил.

О потере говорит последовательность `knowledge_change_losses`: она растёт и тогда, когда запись в таблицу
невозможна. Восстановление — перечитать архив и найти удалённые строки.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.intake_repo import ArchiveState


async def count_losses(s: AsyncSession) -> int:
    return int(await s.scalar(text(
        "SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM knowledge_change_losses")) or 0)


async def _requeue_missing(s: AsyncSession) -> None:
    """Перечитывание архива не заметит удалённых: их строк в events уже нет."""
    await s.execute(text(
        "INSERT INTO knowledge_changes (event_row_id) SELECT k.event_row_id FROM knowledge_events k"
        " WHERE k.event_row_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id = k.event_row_id)"))


async def recover_losses(s: AsyncSession, state: ArchiveState) -> int:
    """→ сколько новых потерь. Меняет `state`, сохраняет его вызывающий.

    Счётчик виден раньше, чем закоммичено само событие. Поэтому архив перечитывается, только когда
    закончились все транзакции, начатые до обнаружения потери."""
    losses = await count_losses(s)
    if losses != state.losses:
        fresh = max(losses - state.losses, 1)
        state.losses = losses
        state.loss_xid = await s.scalar(text("SELECT CAST(CAST(pg_current_xact_id() AS text) AS bigint)"))
        return fresh
    if state.loss_xid is not None and await s.scalar(text(
            "SELECT CAST(CAST(pg_snapshot_xmin(pg_current_snapshot()) AS text) AS bigint) > CAST(:xid AS bigint)"),
            {"xid": state.loss_xid}):
        await _requeue_missing(s)
        state.restart()
        state.loss_xid = None
    return 0
