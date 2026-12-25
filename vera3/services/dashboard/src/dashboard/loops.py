"""Фоновые циклы одного процесса: отметки между шагами, здоровье и остановка после текущего шага.

Цикл отдыхает через `pause`, а не `asyncio.sleep`: так видно, что шаг закончен. Вне `Loops` (служба vera3-finance,
тесты) `pause` — обычная пауза."""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine
from contextlib import suppress
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Spec:
    """Шаг дольше `step_s` считается зависшим."""
    name: str
    start: Callable[[], Coroutine[Any, Any, None]]
    step_s: float = 1800


@dataclass
class _Mark:
    spec: Spec
    due: float  # когда должен начаться (или начался) текущий шаг
    resting: bool = False


_current: ContextVar[tuple[Loops, Spec] | None] = ContextVar("pult_loop", default=None)


async def pause(seconds: float, wake: asyncio.Event | None = None) -> None:
    """Отдых между шагами: до `seconds` или до `wake`. При остановке цикл заканчивается здесь."""
    current = _current.get()
    mark = current[0].rest(current[1], seconds) if current else None
    try:
        if wake is None:
            await asyncio.sleep(seconds)
        else:
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), seconds)
    finally:
        if mark:
            mark.resting, mark.due = False, time.monotonic()


class Loops:
    def __init__(self, specs: list[Spec]) -> None:
        self._started = time.monotonic()
        self._stopping = False
        self._marks: dict[asyncio.Task[Any], _Mark] = {}
        self._tasks: dict[Spec, asyncio.Task[None]] = {}
        for spec in specs:
            context = copy_context()
            context.run(_current.set, (self, spec))
            task = asyncio.create_task(spec.start(), name=spec.name, context=context)
            task.add_done_callback(report)
            self._tasks[spec] = task

    def rest(self, spec: Spec, seconds: float) -> _Mark:
        if self._stopping:
            raise asyncio.CancelledError
        task = asyncio.current_task()
        assert task is not None
        mark = self._marks[task] = _Mark(spec, time.monotonic() + seconds, resting=True)
        return mark

    def _own(self, spec: Spec) -> list[tuple[asyncio.Task[Any], _Mark]]:
        """Цикл может состоять из нескольких задач: у каждой своя отметка."""
        return [(t, m) for t, m in self._marks.items() if m.spec is spec and not t.done()]

    def stale(self) -> list[str]:
        """Циклы, которые упали или не отметились в срок. Сам закончившийся цикл (выключен настройкой) здоров."""
        now, found = time.monotonic(), []
        for spec, task in self._tasks.items():
            if task.done():
                bad = task.cancelled() or task.exception() is not None
            else:
                dues = [mark.due for _, mark in self._own(spec)] or [self._started]
                bad = now > min(dues) + spec.step_s
            if bad:
                found.append(spec.name)
        return found

    async def finish(self, grace_s: float) -> None:
        """Отдыхающие заканчиваются сразу, работающие доводят шаг до конца, но не дольше `grace_s`."""
        self._stopping = True
        busy = []
        for spec, task in self._tasks.items():
            own = self._own(spec)
            for one, mark in own:
                if mark.resting:
                    one.cancel()
                else:
                    busy.append(one)
            if not own and not task.done():
                busy.append(task)  # первый шаг ещё идёт
        if busy:
            _, late = await asyncio.wait(busy, timeout=grace_s)
            if late and grace_s:
                log.warning("loops stopped in the middle of a step: %s", sorted({t.get_name() for t in late}))
        await self.cancel()

    async def cancel(self) -> None:
        self._stopping = True
        for task in self._tasks.values():
            task.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)


def report(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and (error := task.exception()):
        log.error("loop %s died: %s", task.get_name(), type(error).__name__)
