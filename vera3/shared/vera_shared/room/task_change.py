"""Ход работы одним вызовом: несколько шагов в одной транзакции, под одной проверкой аренды.

Правила каждого шага живут в его модуле (`*_held`), здесь только порядок и общий откат.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.office import file_barrier
from vera_shared.room import agent_pause, session_runs, task_progress, task_update, task_wait
from vera_shared.room.task_errors import StaleLease
from vera_shared.room.task_fields import check_changes
from vera_shared.room.task_lease import held_row

Step = Callable[[AsyncSession, RoomTaskRow], Awaitable[dict[str, Any]]]


class StepRefused(Exception):
    """Шаг отказал, транзакция отменена целиком."""

    def __init__(self, step: str, cause: Exception) -> None:
        super().__init__(step)
        self.step, self.cause = step, cause


@dataclass(frozen=True)
class Changed:
    task: dict[str, Any]                # карточка после последнего шага и его подсказки
    run: dict[str, Any] | None = None
    estimate_hint: str | None = None


async def change(*, room: str, task_id: str, agent: str, fencing_token: int, instance: str | None = None,
                 run: dict[str, Any] | None = None, fields: dict[str, Any] | None = None,
                 progress: dict[str, Any] | None = None, state: dict[str, Any] | None = None,
                 wait: dict[str, Any] | None = None, estimate_only: dict[str, Any] | None = None) -> Changed:
    """Каждый шаг: аргументы своей функции `*_held`. Ожидание последнее: запись о ходе работы его снимает."""
    marked: list[session_runs.MarkedRun] = []
    held = {"room": room, "task_id": task_id, "agent": agent, "fencing_token": fencing_token, "instance": instance}

    async def mark(s: AsyncSession, row: RoomTaskRow) -> dict[str, Any]:
        task, done = await session_runs.run_held(s, row, **run)
        marked.append(done)
        return task

    async def set_wait(s: AsyncSession, row: RoomTaskRow) -> dict[str, Any]:
        return await task_wait.wait_held(s, row, **{**wait, "ci": bool(wait.get("ci"))}, check=check)

    steps: list[tuple[str, Step]] = [(name, step) for name, given, step in (
        ("run", run, mark),
        ("fields", fields, lambda s, row: task_update.update_held(s, row, **fields)),
        ("estimate_only", estimate_only, lambda s, row: task_progress.estimate_held(s, row, **estimate_only)),
        ("progress", progress, lambda s, row: task_progress.progress_held(s, row, **progress)),
        ("state", state, lambda s, row: task_progress.set_state_held(s, row, **state)),
        ("wait", wait, set_wait)) if given]
    if not steps:
        raise ValueError("nothing to change")
    said = "\n".join(filter(None, [(fields or {}).get("note"), (progress or {}).get("result"),
                                   (estimate_only or {}).get("estimate_reason"),
                                   (state or {}).get("reason"), (wait or {}).get("reason")]))
    _check(task_id, fields, state, wait)
    check = await _pinned(held, wait, said) if wait and wait.get("ci") else None
    task: dict[str, Any] = {}
    hint = None
    try:
        async with get_session() as s:
            if (fields or {}).get("project") is not None:
                await file_barrier.enter(s)     # раньше любой другой блокировки
            row = await held_row(s, room, task_id, agent, fencing_token, instance, text=said)
            for name, step in steps:
                try:
                    task = await step(s, row)
                except Exception as exc:
                    raise StepRefused(name, exc) from exc
                hint = task.get("estimate_hint", hint)
    except StaleLease:
        # Аренды нет, а шаг один: снять паузу исполнителя. Правила в `agent_pause`.
        only_resume = [name for name, _ in steps] == ["state"] and state["state"] == "resumed"
        lifted = await agent_pause.lift(room=room, task_id=task_id, agent=agent,
                                        reason=state["reason"]) if only_resume else None
        if lifted is None:
            raise
        return Changed(lifted)
    for done in marked:
        await done.save_usage()
    return Changed(task, marked[0].view() if marked else None, hint)


def _check(task_id: str, fields: dict[str, Any] | None, state: dict[str, Any] | None,
           wait: dict[str, Any] | None) -> None:
    """Что видно без карточки, до обращения к базе и к GitHub."""
    step = "fields"
    try:
        check_changes(task_id, **(fields or {}))
        if state:
            step = "state"
            task_progress.check_state(state["state"])
        if wait:
            step = "wait"
            task_wait.check_wait(wait["until_seconds"], wait["reason"], None, wait.get("ci"))
    except ValueError as exc:
        raise StepRefused(step, exc) from exc


async def _pinned(held: dict[str, Any], wait: dict[str, Any], said: str) -> Any:
    """GitHub отвечает до транзакции."""
    try:
        return await task_wait.pin_for_holder(**held, text=said, ci=wait["ci"])
    except ValueError as exc:
        raise StepRefused("wait", exc) from exc
