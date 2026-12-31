"""Брокер перезапустился посреди прогона (`worker_lost`): работа продолжается под той же арендой.

Карточка не возвращается в очередь, сбой ей не засчитывается, пауза исполнителю не нужна. Новый прогон
идёт с новым ключом, той же сессией CLI, моделью и веткой. След и строка прежнего прогона закрываются в
той же транзакции, что записывает новый: второго прогона карточки не бывает. Сам запрос ставит
broker_check.locate, он же ждёт, пока Брокер поднимется.

Правок прерванного прогона в каталоге уже нет: Брокер начинает каждый прогон с чистой ветки."""
from __future__ import annotations

from dataclasses import replace

from vera_shared.office.executors.broker_journal import journal
from vera_shared.office.executors.broker_port import BrokerRunRequest
from vera_shared.office.executors.broker_progress import RunOutcome
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder

WORKER_LOST = "worker_lost"
#: дальше карточку, под которой Брокер падает раз за разом, судит обычный счёт сбоев
CONTINUE_LIMIT = 5
_MARK = ":again"
#: правила и текст карточки повторяются: сессия может и не подняться
RESUME = (
    "Прежний прогон этого задания прервал перезапуск сервера, продолжай с того же места. Рабочий "
    "каталог начат заново: незаконченные правки в нём не сохранились. Сверь файлы, повтори свои "
    "правки и доведи задание до конца. Само задание ниже, оно прежнее.\n\n")


def _next_key(key: str) -> str | None:
    first, _, count = key.partition(_MARK)
    number = int(count or 0) + 1
    return f"{first}{_MARK}{number}" if number <= CONTINUE_LIMIT else None


async def continue_lost(who: LeaseHolder, run: ActiveRun, outcome: RunOutcome) -> bool:
    """True — прогон продолжает `run.followed_by`. Прогон, который мог отправить ветку, сдаётся."""
    if (outcome.error_class != WORKER_LOST or run.request is None or run.stale or run.may_have_branch
            or run.submitter not in (None, who.principal)
            or (key := _next_key(run.key)) is None):
        return False
    session = run.session or run.request.session_id
    request = replace(run.request, idempotency_key=key, session_id=session,
                      prompt=RESUME + run.request.prompt.removeprefix(RESUME))
    await replace_run(who, run, request)
    return True


async def replace_run(who: LeaseHolder, run: ActiveRun, request: BrokerRunRequest) -> None:
    """Finish the interrupted run and reserve the next idempotency key in one fenced transaction."""
    key = request.idempotency_key
    following = ActiveRun(
        run.room, run.task_id, run.fencing, 0, run.project_key, key, run.repo, adopted=True,
        provider=run.provider, card=run.card, rework=run.rework, pick=run.pick,
        submitter=run.submitter, request=request, extended_at=run.extended_at, lost_run=run.run_id)
    await journal(who, following, "submitting", replaces=run.key)
    run.followed_by = following


async def without_session(who: LeaseHolder, run: ActiveRun) -> None:
    """Брокер не возобновляет эту сессию: тот же ключ и задание, но сессия новая."""
    if run.request is not None:
        run.request = replace(run.request, session_id=None)
        await journal(who, run, "submitting")
