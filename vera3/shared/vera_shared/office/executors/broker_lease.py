"""Карточка под арендой прогона: строка отчёта, проверка аренды и освобождение."""
from __future__ import annotations

import logging

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import retry_repo
from vera_shared.office.executors.broker_answers import AnswerChanged, answer_pending
from vera_shared.office.executors.broker_return_record import record_return
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_run_store import erase_ended
from vera_shared.office.executors.broker_voice import bind_voice_result
from vera_shared.office.pm_model_fit import is_architecture
from vera_shared.room import qa, task_lifecycle, task_progress
from vera_shared.room.ci_hand_in import HandIn, wait_reason
from vera_shared.room.ci_wait import CiCheck
from vera_shared.room.owner_block import OwnerBlock
from vera_shared.room.personal import is_personal
from vera_shared.room.task_errors import StaleLease, TaskBusy, TaskNotFound
from vera_shared.room.task_lease import held_row

log = logging.getLogger(__name__)


async def report(who: LeaseHolder, run: ActiveRun, text: str) -> None:
    await task_progress.progress(room=run.room, task_id=run.task_id, agent=who.principal,
                                 fencing_token=run.fencing, result=text, instance=who.instance)


async def _mark_temporary(who: LeaseHolder, run: ActiveRun, code: str) -> None:
    """До release: проход диспетчера сразу после него уже видит причину возврата."""
    try:
        async with get_session() as s:
            if not await retry_repo.mark_returned(s, run.room, run.task_id, who.instance_id,
                                                  run.fencing, code):
                await record_return(s, run.room, run.task_id, who.principal, run.fencing, code)
            await s.commit()
    except Exception as exc:  # без пометки возврат постоянный, но аренду отпустить надо
        log.warning("return of %s not marked: %s", run.task_id, type(exc).__name__)


async def release_run(who: LeaseHolder, run: ActiveRun, status: str, note: str,
                      temporary: str | None = None, *, review: str | None = None,
                      ci: tuple[CiCheck, HandIn] | None = None, answer: str | None = None) -> bool:
    """temporary — код временной причины (retry_repo.TEMPORARY): карточку предложат снова.
    review — PR сдан: карточка ждёт проверки, а не помощи. ci — и сначала его полного CI;
    True — это ожидание началось."""
    if temporary in retry_repo.TEMPORARY:
        await _mark_temporary(who, run, temporary)

    async def release(as_status: str, answer: str | None = None, *, completed: bool = False) -> bool:
        held = as_status == "blocked"
        async with get_session() as s:
            card = await held_row(s, run.room, run.task_id, who.principal, run.fencing, who.instance,
                                  files=False, text=note or "")
            if (as_status == "done" or answer or held and review) and await answer_pending(s, card.room, card.task_id):
                raise AnswerChanged
            # Keep the model requirement even when the worker never started.
            checkpoint = note
            if (as_status in {"open", "blocked"} and note is not None
                    and is_architecture(None, card.note) and not is_architecture(None, note)):
                checkpoint += " (архитектурная задача)"
            result = await bind_voice_result(s, card, run, answer) if answer else None
            if (completed and as_status == "blocked" and not answer and run.updates.submit == "done"
                    and not run.task_id.startswith("help-") and not run.stale and not run.rework
                    and not run.pr and not run.ci and not run.stop_asked and not run.publishing
                    and run.outcome and run.outcome.kind == "completed" and not run.outcome.incomplete
                    and run.published and not run.published.get("branch") and not run.published.get("error_class")
                    and run.published.get("files") == 0 and not is_personal(card)
                    and not any(ref.get("kind") == "voice_command" for ref in card.refs or [])
                    and not await qa.latest(s, card)):
                result = run.updates.owner_result()
            row = await task_lifecycle.release_held(
                s, card, status="done" if result else as_status, note=checkpoint, owner_result=result,
                review=review if held else None, ci=ci if held else None)
        return held and ci is not None and row["waiting_reason"] == wait_reason(ci[0])
    try:
        waits = await release(status, answer, completed=True)
    except OwnerBlock:  # карточка ждёт владельца: open запрещён, и повтор ничего не изменит
        waits = await release("blocked")
    except TaskBusy:  # заверенная карточка: можно только open, автоподбор её не выдаёт
        waits = await release("open")
    await erase_ended()
    return waits


async def lease_held(who: LeaseHolder, run: ActiveRun) -> bool:
    try:
        async with get_session() as s:
            await held_row(s, run.room, run.task_id, who.principal, run.fencing, who.instance,
                           renew=False)  # a silent broker must lose the card, the check may not prolong it
    except (StaleLease, TaskNotFound):
        return False
    return True
