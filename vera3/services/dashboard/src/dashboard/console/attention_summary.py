"""Сводка «что зависло» для пунктов меню Пульта: по разделам число вопросов и число блокировок.

Один серверный ответ на все окна. Раздел добавляется регистрацией источника через `source`:
клиентский компонент и сам ответ при этом не меняются. Правила и ограничения — docs/pult-attention-counter.md.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable

from pydantic import BaseModel
from vera_shared.journal import proposals as vera_proposals
from vera_shared.memory import agent_memory
from vera_shared.room.attention import (
    BLOCKED,
    CANCELLED,
    DONE,
    LEASE_EXPIRED,
    PAUSED,
    STALE_PROGRESS,
)
from vera_shared.timeutil import utc_naive_now

from dashboard.console import prompt_proposals
from dashboard.console.finance import bybit_setup, review_queue
from dashboard.console.inbox import clarifications
from dashboard.console.studio_team import state as studio_state
from dashboard.console.waits import asks_owner
from dashboard.poll_read import PollRead
from dashboard.tasks_service import TaskItem, load_open

log = logging.getLogger(__name__)

SOURCE_TIMEOUT_S = 8.0
FINAL = (DONE, CANCELLED)
#: Состояния, в которых работа стоит, если доска ещё не назвала стадию карточки.
STANDING = (BLOCKED, STALE_PROGRESS, LEASE_EXPIRED)


class Count(BaseModel):
    questions: int = 0
    blocked: int = 0


class AttentionSummary(BaseModel):
    """`sections` — по ключам разделов `APPS`; `unavailable` — разделы, чей источник не ответил:
    клиент оставляет по ним прежние числа, ноль из «неизвестно» не получается."""
    sections: dict[str, Count]
    unavailable: list[str]


class SourceUnavailable(Exception):
    """Источник не смог дать число; это не ноль."""


Source = Callable[[], Awaitable[dict[str, Count]]]
_SOURCES: list[tuple[tuple[str, ...], Source]] = []


def source(*sections: str) -> Callable[[Source], Source]:
    """Регистрирует источник чисел для разделов `sections` (ключи из `apps.js`)."""
    def register(read: Source) -> Source:
        _SOURCES.append((sections, read))
        return read
    return register


def task_kind(item: TaskItem) -> str | None:
    """Чем карточка зависла: `questions`, `blocked` или ничем (`None`). Элемент считается один раз, вопрос важнее.

    Блокировка — стадия «stuck» доски: работа стоит и это не вопрос владельцу. Пауза владельца,
    ожидание срока или CI, проверка и релиз сюда не попадают. Закрытые не считаются.
    """
    att = item.attention
    if item.row.status in FINAL or att.state in FINAL:
        return None
    if asks_owner(item):
        return "questions"
    if item.voice_delivery is not None or att.owner_paused or att.state == PAUSED:
        return None
    if att.board_stage is not None:
        stuck = att.board_stage == "stuck"
    else:
        stuck = att.question_blocked or att.dependency_blocked or att.state in STANDING
    return "blocked" if stuck else None


def count_tasks(items: Iterable[TaskItem]) -> Count:
    total = Count()
    for item in items:
        kind = task_kind(item)
        if kind:
            setattr(total, kind, getattr(total, kind) + 1)
    return total


@source("tasks")
async def _tasks() -> dict[str, Count]:
    return {"tasks": count_tasks(await load_open(utc_naive_now()))}


@source("inbox")
async def _inbox() -> dict[str, Count]:
    return {"inbox": Count(questions=len(await clarifications.pending()))}


@source("prompt-proposals")
async def _proposals() -> dict[str, Count]:
    rows = await studio_state.rows(prompt_proposals.KIND, states=("pending",))
    return {"prompt-proposals": Count(questions=len(rows))}


@source("approvals")
async def _studio_runs() -> dict[str, Count]:
    """Запуски агентов, ждущие подтверждения владельца."""
    return {"approvals": Count(questions=len(await studio_state.rows("run", states=("review",))))}


@source("vera-approvals")
async def _vera_approvals() -> dict[str, Count]:
    proposed, memories = await asyncio.gather(vera_proposals.pending(None), agent_memory.pending_agent_memories(None))
    return {"vera-approvals": Count(questions=len(proposed) + len(memories))}


@source("finance")
async def _finance() -> dict[str, Count]:
    """Операции на разбор и вопросы Финансиста: то же, что числа в меню Финансов."""
    # Под тем же подключением Bybit, что у меню Финансов: иначе отпечаток другой, и два читателя по очереди пересобирают разбор.
    async with bybit_setup.active(optional=True):
        numbers = await review_queue.counts(ready=True)
    if numbers["questions"] is None:
        raise SourceUnavailable("finance")
    return {"finance": Count(questions=numbers["review"] + numbers["questions"])}


async def _read(sections: tuple[str, ...], read: Source) -> tuple[dict[str, Count], list[str]]:
    try:
        return await asyncio.wait_for(read(), SOURCE_TIMEOUT_S), []
    except Exception:  # noqa: BLE001 - один источник не должен ронять все числа меню
        log.warning("Источник сводки %s не ответил", sections, exc_info=True)
        return {}, list(sections)


_summary = PollRead[AttentionSummary]()


async def attention_summary() -> AttentionSummary:
    return await _summary.get(_build_summary)


async def _build_summary() -> AttentionSummary:
    parts = await asyncio.gather(*(_read(sections, read) for sections, read in _SOURCES))
    found: dict[str, Count] = {}
    missing: list[str] = []
    for counts, lost in parts:
        found.update(counts)
        missing.extend(lost)
    return AttentionSummary(sections=found, unavailable=missing)
