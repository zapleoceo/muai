"""Память Финансиста о разобранном (`financier_seen`, миграция 108): что разобрано, на каком входе и сколько сбоев.

Сбой разбор не останавливает: он повторяется после паузы, которая растёт до получаса.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.backoff import exp_backoff
from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier.tables import seen_table
from dashboard.console.studio_team import state as st

_STEPS = 6  # дальше пауза не растёт


def pause(attempts: int) -> timedelta:
    return timedelta(seconds=exp_backoff(attempts, 60, cap=1800))


def resting(attempts: int, since: datetime, now: datetime) -> bool:
    """После сбоя пауза ещё не прошла."""
    return attempts > 0 and now - since < pause(attempts)


def failing(memory: dict[str, Any] | None, now: datetime) -> bool:
    return bool(memory and memory["outcome"] == "error" and resting(memory["attempts"], memory["updated_at"], now))


def rest_sql(alias: str) -> str:
    """То же, что `failing`, в запросе: сбой и пауза после него ещё идёт. Значения даёт `rest_params`."""
    steps = " OR ".join(f"({alias}.attempts {'>=' if n == _STEPS else '='} {n} AND {alias}.updated_at > :rest{n})"
                        for n in range(1, _STEPS + 1))
    return f"({alias}.outcome <> 'done' AND ({steps}))"


def rest_params(now: datetime) -> dict[str, datetime]:
    return {f"rest{n}": now - pause(n) for n in range(1, _STEPS + 1)}


async def remember_receipts(tx_id: int, event_ids: set[int], print_: str) -> None:
    if not event_ids:
        return
    async with st._use() as s:
        factory = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        stmt = factory(seen_table).values([
            {"subject": f"receipt:{tx_id}:{event_id}", "fingerprint": print_, "outcome": "done",
             "updated_at": utc_naive_now()} for event_id in sorted(event_ids)
        ])
        await s.execute(stmt.on_conflict_do_nothing(index_elements=["subject"]))


async def reviewed_by_code(subjects: list[str]) -> list[str]:
    """Что из перечисленного разобрано без модели: снова разобрать это ничего не стоит и ничего не теряет."""
    t = seen_table.c
    async with st._use() as s:
        return list((await s.execute(select(t.subject).where(
            t.subject.in_(subjects), t.outcome == "done", t.fingerprint.startswith("d:")))).scalars())


async def seen(subject: str) -> dict[str, Any] | None:
    async with st._use() as s:
        row = (await s.execute(select(seen_table).where(seen_table.c.subject == subject))).mappings().first()
    return dict(row) if row else None


async def seen_at(subjects: list[str]) -> dict[str, datetime]:
    """Когда разобрано каждое из перечисленного."""
    if not subjects:
        return {}
    t = seen_table.c
    async with get_session() as s:
        return dict((await s.execute(select(t.subject, t.updated_at).where(
            t.subject.in_(subjects), t.outcome == "done"))).all())


async def failure_subject(tx_id: int) -> str:
    """Где считаются сбои: сбой повторного разбора не стирает прежний подтверждённый результат."""
    memory = await seen(f"tx:{tx_id}")
    return f"retry:tx:{tx_id}" if memory and memory["outcome"] == "done" else f"tx:{tx_id}"


async def settled_before(subjects: list[str], moment: datetime) -> list[str]:
    """Что из перечисленного разобрано раньше указанного времени."""
    t = seen_table.c
    async with get_session() as s:
        return list((await s.execute(select(t.subject).where(
            t.subject.in_(subjects), t.outcome == "done", t.updated_at < moment))).scalars())


async def forget(subjects: list[str]) -> None:
    """Вернуть в очередь: отметки разбора нет, операция снова новая."""
    if subjects:
        async with st._use() as s:
            await s.execute(delete(seen_table).where(seen_table.c.subject.in_(subjects)))


def _core(print_: str) -> str:
    # Перед отпечатком может стоять отметка способа разбора (`d:` или `m<версия правил>:`), вход она не меняет.
    return print_.rsplit(":", 1)[-1]


def settled(memory: dict[str, Any] | None, print_: str) -> bool:
    """Разбирать снова не нужно: тот же вход уже разобран."""
    return bool(memory and memory["outcome"] == "done" and _core(memory["fingerprint"]) == _core(print_))


async def remember(subject: str, print_: str, outcome: str, *, at: datetime | None = None) -> None:
    """`at` — начало разбора: сведения, пришедшие во время него, остаются поводом для пересмотра."""
    before = await seen(subject)
    attempts = 0 if outcome == "done" else (before["attempts"] if before and before["fingerprint"] == print_ else 0) + 1
    values = {"fingerprint": print_, "attempts": attempts, "outcome": outcome,
              "updated_at": at or utc_naive_now()}
    async with st._use() as s:
        if before is None:
            await s.execute(insert(seen_table).values(subject=subject, **values))
        else:
            await s.execute(update(seen_table).where(seen_table.c.subject == subject).values(**values))
