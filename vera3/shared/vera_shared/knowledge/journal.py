"""Потери журнала `knowledge_changes`: триггер не смог записать номер события, но само событие сохранил.

О потере говорит последовательность `knowledge_change_losses`: она растёт и тогда, когда запись в таблицу
невозможна. Восстановление — перечитать архив и найти удалённые строки. Если отказал и счётчик, неисправность
находит `journal_works`.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.intake_repo import ArchiveState

_TRIGGERS = 3
#: до какого размера журнал дополняется удалёнными строками: восстановление не обгоняет разбор
REQUEUE_ROWS = 1000


async def count_losses(s: AsyncSession) -> int:
    return int(await s.scalar(text(
        "SELECT CASE WHEN is_called THEN last_value ELSE 0 END FROM knowledge_change_losses")) or 0)


async def last_change(s: AsyncSession) -> int:
    return int(await s.scalar(text("SELECT last_value FROM knowledge_changes_id_seq")) or 0)


async def triggers_on(s: AsyncSession) -> bool:
    found = await s.scalar(text(
        "SELECT count(*) FROM pg_trigger WHERE tgrelid = CAST('events' AS regclass) AND tgenabled IN ('O', 'A')"
        " AND tgname IN ('knowledge_event_added', 'knowledge_event_changed', 'knowledge_event_removed')"))
    return bool(found == _TRIGGERS)


async def journal_works(s: AsyncSession) -> bool:
    """Триггеры включены и строка в журнал пишется. Пробная строка откатывается, номера из журнала не берёт."""
    if not await triggers_on(s):
        return False
    probe = await s.begin_nested()
    try:
        await s.execute(text("INSERT INTO knowledge_changes (id, event_row_id) VALUES (0, 0)"))
    except DBAPIError:
        return False
    finally:
        await probe.rollback()
    return True


async def _requeue_missing(s: AsyncSession) -> bool:
    """→ все ли удалённые найдены. Перечитывание архива их не заметит: строк в events уже нет.

    Разобранная строка теряет `event_row_id`, поэтому каждый проход берёт следующие, но только в свободное
    место: пока в журнале REQUEUE_ROWS записей, новых не добавляется."""
    waiting = int(await s.scalar(text(
        "SELECT count(*) FROM (SELECT 1 FROM knowledge_changes LIMIT :rows) q"), {"rows": REQUEUE_ROWS}) or 0)
    room = REQUEUE_ROWS - waiting
    if room <= 0:
        return False
    added = await s.scalars(text(
        "INSERT INTO knowledge_changes (event_row_id) SELECT k.event_row_id FROM knowledge_events k"
        " WHERE k.event_row_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM events e WHERE e.id = k.event_row_id)"
        " AND NOT EXISTS (SELECT 1 FROM knowledge_changes c WHERE c.event_row_id = k.event_row_id)"
        " LIMIT :rows RETURNING event_row_id"), {"rows": room})
    return len(added.all()) < room


async def _current_xid(s: AsyncSession) -> int:
    return int(await s.scalar(text("SELECT CAST(CAST(pg_current_xact_id() AS text) AS bigint)")) or 0)


async def recover_losses(s: AsyncSession, state: ArchiveState) -> tuple[int, bool]:
    """→ сколько новых потерь и исправен ли журнал. Меняет `state`, сохраняет его вызывающий.

    Счётчик виден раньше, чем закоммичено само событие. Поэтому архив перечитывается, только когда
    закончились все транзакции, начатые до обнаружения потери. Пока журнал неисправен, срок отодвигается:
    потери этого времени мог не посчитать и счётчик."""
    losses = await count_losses(s)
    fresh = max(losses - state.losses, 1) if losses != state.losses else 0
    if fresh:
        state.losses, state.loss_xid = losses, await _current_xid(s)
    if not await journal_works(s):
        state.loss_xid = await _current_xid(s)
        return fresh, False
    if not fresh and state.loss_xid is not None and await s.scalar(text(
            "SELECT CAST(CAST(pg_snapshot_xmin(pg_current_snapshot()) AS text) AS bigint) > CAST(:xid AS bigint)"),
            {"xid": state.loss_xid}) and await _requeue_missing(s):
        state.restart()
        state.loss_xid = None
    return fresh, True
