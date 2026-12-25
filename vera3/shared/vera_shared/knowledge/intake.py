"""Проход, который наполняет очередь знаний из `events`: сначала изменения, потом кусок архива.

Один проход — одна короткая транзакция под замком. Обрыв в любом месте откатывает её целиком,
следующий проход читает то же самое. Модель не зовётся, факты не пишутся.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.knowledge import intake_repo as repo
from vera_shared.knowledge.accounts import SourceAccounts, load_accounts
from vera_shared.knowledge.answers import answering_rows
from vera_shared.knowledge.journal import last_change, recover_losses
from vera_shared.knowledge.mode import FactsMode, facts_mode
from vera_shared.knowledge.planner import Plan, plan_batch
from vera_shared.knowledge.queue import advance
from vera_shared.timeutil import utc_naive_now


@dataclass
class PassReport:
    """Только счётчики: ни текста, ни имён, ни адресов."""
    changes: int = 0
    archive: int = 0
    lost: int = 0
    journal_ok: bool = True
    counts: Counter[str] = field(default_factory=Counter)

    @property
    def busy(self) -> bool:
        return bool(self.changes or self.archive)


async def _take(s: AsyncSession, row_ids: list[int], accounts: SourceAccounts, now: datetime) -> Plan:
    if not row_ids:
        return Plan()
    views = await repo.load_views(s, row_ids, accounts.is_open)
    known = await repo.load_tracked(s, row_ids, views)
    # Без разбора фактов отсев остаётся прежним: лишний запрос к событиям тени не нужен.
    answers = frozenset() if facts_mode() is FactsMode.OFF else await answering_rows(s, views)
    # Длинные тексты разбираются секунды: в потоке цикл событий свободен для разбора входящих.
    plan = await asyncio.to_thread(plan_batch, row_ids, views, known, accounts.is_open, now, answers)
    await repo.write_plan(s, plan, now)
    return plan


def _reopen(state: repo.ArchiveState, accounts: SourceAccounts) -> bool:
    """Источник, чьи события пропускались, снова открыт: архив проходится заново, повторы ничего не пишут."""
    if not any(accounts.is_open(*pair) for pair in state.closed):
        return False
    state.restart()
    return True


async def run_pass(batch: int, pause_s: float = 0) -> PassReport | None:
    """None — работает другой процесс или с прошлого прохода не вышла пауза, общая на все реплики.

    Архив ждёт, пока журнал изменений не разобран: правка и отзыв важнее старого события."""
    accounts = await load_accounts()
    async with get_session() as s:
        if not await repo.try_lock(s):
            return None
        now, state = utc_naive_now(), await repo.load_archive(s)
        if state.updated_at and (now - state.updated_at).total_seconds() < pause_s:
            return None
        waiting = state.loss_xid
        (lost, journal_ok), top = await recover_losses(s, state), await last_change(s)
        reopened = _reopen(state, accounts)
        changes = await repo.next_changes(s, batch)
        changed = await _take(s, list(dict.fromkeys(row for _, row in changes)), accounts, now)
        await repo.drop_changes(s, [number for number, _ in changes])
        state.floor = changes[-1][0] if len(changes) == batch else max(top, state.floor)
        for pair in changed.closed:
            state.closed.setdefault(pair, 0)
        rows = await repo.next_archive(s, state.cursor, batch) if len(changes) < batch else []
        old = await _take(s, [row_id for _, row_id in rows], accounts, now)
        state.closed.update(old.closed)
        state.cursor = advance(state.cursor, rows)
        report = PassReport(len(changes), len(rows), lost, journal_ok, changed.counts + old.counts)
        if report.busy or reopened or state.loss_xid != waiting:
            await repo.save_archive(s, state, now)
    return report
