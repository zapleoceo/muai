"""След прогона брокера вне памяти процесса: событие progress с полем broker_run.

`submitting` пишется до постановки, `refused` — если брокер точно ничего не создал, `started` —
с номером прогона, `settled` — перед освобождением карточки с итогом. Текст карточки, с которым
ставился прогон, пишется один раз, в `submitting`; в остальных событиях — только его отпечаток.
Вместе со `started` отмечаются прочитанными ответы, вошедшие в задание этого прогона.
В `settled` поле `work` — отрезки работы по часам брокера, если известны все их границы.
После аварии или потери аренды следующий исполнитель находит прежний прогон
(broker_repo.open_submission) и не ставит второй."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import asdict
from typing import Literal

from vera_shared.db.engine import get_session
from vera_shared.office.executors.broker_answers import ANSWER_CHANGED, ANSWER_REWORK, run_answers
from vera_shared.office.executors.broker_marks import CHECKED, card_sha
from vera_shared.office.executors.broker_port import BrokerEvent, BrokerJobs
from vera_shared.office.executors.broker_progress import full_sha, outcome_of
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_run_store import close_left, finish_run, keep_run
from vera_shared.room.questions import mark_read
from vera_shared.room.task_events import record_event
from vera_shared.room.task_lease import held_row

log = logging.getLogger(__name__)

MAX_PAGES = 100
STOP_POLL_S = 0.5
_TEXT = {"submitting": "broker: ставлю прогон", "refused": "broker: брокер отказал, прогона нет",
         "started": "broker: прогон {} записан",
         "settled": "broker: итог прогона {} получен",
         CHECKED: "broker: срок сверки прогона {} истёк, постановка закрыта"}


def _handed(run: ActiveRun) -> dict[str, str | None] | None:
    """Что прогон сдал: по ветке доработка находит прошлый PR. Прогон, законченный без правок, тоже
    сдан. None — прогон сорвался или правки не отправлены."""
    pub = run.publication or {}
    if run.checkpoint_block or pub.get("error_class") or (
        run.stale and (run.stale != ANSWER_CHANGED or not pub.get("branch"))
    ):
        return None
    if not pub.get("branch") and (run.outcome is None or run.outcome.kind != "completed"):
        return None
    return {"branch": pub.get("branch"), "sha": full_sha(pub),
            "pr": run.pr.url if run.pr else None}


async def journal(who: LeaseHolder, run: ActiveRun,
                  state: Literal["submitting", "refused", "started", "settled", "checked"], *,
                  replaces: str | None = None) -> None:
    """Под арендой: чужая аренда даёт StaleLease, и постановки не будет.
    replaces — ключ прерванного прогона: он закрывается вместе с записью продолжающего."""
    mark = {"state": state, "key": run.key, "run_id": run.run_id or None, "repo": run.repo,
            "card_sha": card_sha(run.card), "retaken": run.retaken,
            "principal": run.submitter or who.principal}
    if run.pick:
        mark["model"] = asdict(run.pick)
    if state == "submitting":
        mark["card"] = run.card
        if run.rework:
            mark["rework"] = asdict(run.rework)
    if state == "settled" and (work := run.work()):
        mark["work"] = work
    if state == "settled" and (handed := _handed(run)):
        mark["handed"] = handed
        if run.stale == ANSWER_CHANGED:
            mark["needs_rework"] = ANSWER_REWORK
        elif (run.updates.submit == "next" and handed["pr"] and run.outcome
              and run.outcome.kind == "completed" and not run.outcome.incomplete):
            mark["submit"] = "next"
        if run.stale != ANSWER_CHANGED and run.pr and run.pr.reason == "needs_rework":
            mark["needs_rework"] = run.pr.notice
        if run.session:
            mark["session"] = run.session
    if state == "settled" and run.base_moved:
        mark["base_moved"] = True
    text = _TEXT[state].format(run.run_id)
    if state == "submitting" and run.lost_run:
        mark["continues"] = run.lost_run
        text = (f"broker: прогон {run.lost_run} прервал перезапуск Брокера, продолжаю"
                f"{' ту же сессию' if run.resumed else ''}")
    async with get_session() as s:
        task = await held_row(s, run.room, run.task_id, who.principal, run.fencing, who.instance)
        if replaces is not None:
            await finish_run(s, replaces, "continued")
        await close_left(s, run)
        await record_event(s, room=run.room, task_id=run.task_id, kind="progress",
                           agent=who.principal, fencing_token=run.fencing,
                           text=text, data={"broker_run": mark})
        if state == "started" and run.request and run.request.answer_versions:
            for question in await run_answers(s, task):
                if run.request.answer_versions.get(str(question["qid"])) == question["answer_id"]:
                    await mark_read(s, task, question["qid"], who.principal)
        await keep_run(s, who, run, state)
        await s.commit()


async def read_rest(broker: BrokerJobs, run_id: int,
                    after_seq: int) -> tuple[tuple[BrokerEvent, ...], int]:
    """Все события после after_seq: брокер отдаёт их страницами."""
    events: list[BrokerEvent] = []
    for _ in range(MAX_PAGES):
        batch = await broker.events(run_id, after_seq)
        events += batch.events
        after_seq = batch.next_after_seq
        if not batch.events or batch.finished:
            break
    return tuple(events), after_seq


async def _catch_up(broker: BrokerJobs, run: ActiveRun) -> None:
    try:
        events, run.after_seq = await read_rest(broker, run.run_id, run.after_seq)
    except Exception as exc:
        log.warning("last events of run %s not read: %s", run.run_id, type(exc).__name__)
        return
    for event in events:
        run.note(event)
    run.end(outcome_of(events) or run.outcome)


async def await_ends(broker: BrokerJobs, runs: list[ActiveRun], wait_s: float) -> None:
    """Дочитывает прогоны при остановке. На отмену законченного прогона брокер отвечает 200, а
    начатую отправку ветки она не прерывает, поэтому итог известен только из событий."""
    deadline = time.monotonic() + wait_s
    while runs:
        await asyncio.gather(*(_catch_up(broker, run) for run in runs))
        runs = [run for run in runs if run.outcome is None]
        if not runs or time.monotonic() >= deadline:
            return
        await asyncio.sleep(STOP_POLL_S)
