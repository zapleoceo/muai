"""Сбой сервера, а не карточки: временный возврат, пауза исполнителя или проекта, одно сообщение.

Кончилось место на диске или пропал аккаунт — так же кончится и следующий прогон. Поэтому карточка
возвращается по временной причине, а исполнитель не берёт новых, пока идёт пауза: она растёт от
сбоя к сбою до PAUSE_MAX и сбрасывается первым нормальным концом. Паузы живут в памяти: после
перезапуска их снова включит первая же такая ошибка."""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import retry_repo
from vera_shared.office.executors.broker_progress import RunOutcome
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.room.messages import already_posted, post_message

log = logging.getLogger(__name__)

DISK_FULL = "workspace_disk_full"
#: следующий прогон этого исполнителя кончится так же, каким бы ни был проект
EXECUTOR_FAULTS = frozenset({
    DISK_FULL, "sandbox_unavailable", "account_unavailable", "worker_lost", "route_disabled",
    "adapter_unavailable", "codex_auth_busy", "auth_failed", "service_unavailable"})
#: сломан каталог или настройка одного проекта, остальные работают
PROJECT_FAULTS = frozenset({
    "workspace_sync_failed", "workspace_lost", "workspace_not_allowed", "workspace_unconfigured"})
#: прогон уже шёл и пропал: виновата может быть и сама карточка, поэтому таких возвратов немного
LOST = frozenset({"worker_lost", "workspace_lost"})
LOST_LIMIT = 3
PAUSE_FIRST = timedelta(minutes=5)
PAUSE_MAX = timedelta(hours=1)
#: ключ паузы самого исполнителя; остальные ключи — проекты
WHOLE = "*"
ALERT_TO = "dot"
OFFERED_AGAIN = "; a server fault, not this card: it will be offered again"
_WHY = {
    DISK_FULL: "на диске сервера брокера кончилось место",
    "sandbox_unavailable": "песочница исполнителя не запускается",
    "account_unavailable": "аккаунт подписки недоступен",
    "worker_lost": "воркер брокера пропал посреди прогона",
    "workspace_sync_failed": "рабочий каталог проекта не обновился",
    "workspace_lost": "рабочий каталог прогона пропал",
}


def fault_scope(outcome: RunOutcome, project: str) -> str | None:
    """Кого остановить: WHOLE, проект или никого (ошибка самой карточки)."""
    if outcome.kind != "failed":
        return None
    if outcome.error_class in EXECUTOR_FAULTS:
        return WHOLE
    return project if outcome.error_class in PROJECT_FAULTS else None


class FaultPauses:
    """Паузы одного исполнителя."""

    def __init__(self) -> None:
        self._until: dict[str, datetime] = {}
        self._streak: dict[str, int] = {}

    def held(self, now: datetime) -> frozenset[str]:
        return frozenset(key for key, until in self._until.items() if now < until)

    def until(self, scope: str) -> datetime:
        return self._until[scope]

    def note(self, outcome: RunOutcome, project: str, now: datetime) -> str | None:
        """Учитывает конец прогона; возвращает ключ начатой паузы. Сбой соседнего прогона во
        время паузы её не растит, а его удачный конец не отменяет."""
        held, scope = self.held(now), fault_scope(outcome, project)
        if scope is None:
            if outcome.kind in ("completed", "timed_out") or outcome.error_class is not None:
                for key in {WHOLE, project} - held:
                    self._streak.pop(key, None)
            return None
        if scope in held:
            return None
        streak = self._streak[scope] = self._streak.get(scope, 0) + 1
        self._until[scope] = now + min(PAUSE_FIRST * 2 ** min(streak - 1, 8), PAUSE_MAX)
        return scope


async def temporary_return(run: ActiveRun, outcome: RunOutcome) -> tuple[str | None, str]:
    """(временная причина возврата или None, добавка к заметке) для карточки, идущей в open."""
    if outcome.kind == "quota":
        return "quota", ""  # прогон отменён с подтверждением: второго рядом не будет
    if outcome.kind == "cancelled" and (run.adopted or run.cancelled or run.stop_asked):
        return "busy", ""  # отменил сам Офис: при остановке или потере аренды
    if outcome.kind == "failed" and outcome.error_class == "workspace_busy":
        return "busy", ""
    if fault_scope(outcome, run.project_key) is None:
        return None, ""
    if outcome.error_class not in LOST:
        return "host_fault", OFFERED_AGAIN
    async with get_session() as s:
        lost = 1 + await retry_repo.returned_times(s, run.room, run.task_id, "run_lost")
    if lost >= LOST_LIMIT:
        return None, (f"; the run was lost {lost} times, this executor does not take the card "
                      "again until a person reopens it")
    return "run_lost", OFFERED_AGAIN


async def note_end(pauses: FaultPauses, who: LeaseHolder, run: ActiveRun) -> None:
    """После освобождения карточки: пауза и сообщение о её причине."""
    if run.outcome is None:
        return
    now = datetime.now(UTC)
    scope = pauses.note(run.outcome, run.project_key, now)
    if scope is not None:
        await _alert(who, run, run.outcome, scope, pauses.until(scope), now)


async def _alert(who: LeaseHolder, run: ActiveRun, outcome: RunOutcome, scope: str,
                 until: datetime, now: datetime) -> None:
    """Одно сообщение на причину в сутки, а не на карточку. Диск общий для всех исполнителей."""
    code = str(outcome.error_class)
    what = "server" if code == DISK_FULL else who.principal if scope == WHOLE else scope
    message_id = f"broker-alert:{code}:{what}:{now:%Y-%m-%d}"
    log.warning("%s: %s paused until %s after run %s: %s", who.principal, what,
                f"{until:%H:%M}Z", run.run_id, code)
    paused = f"исполнитель {who.principal}" if scope == WHOLE else (
        f"проект {scope} у {who.principal}")
    try:
        if await already_posted(run.room, message_id):
            return
        await post_message(
            room=run.room, message_id=message_id, from_agent=who.principal, to_agent=ALERT_TO,
            task_id=run.task_id, status="request",
            body=f"Сбой на сервере брокера: {_WHY.get(code, 'ошибка на стороне брокера')} "
                 f"({outcome.detail}). На паузе {paused}, до {until:%H:%M} UTC, при повторе пауза "
                 f"растёт до {int(PAUSE_MAX.total_seconds() // 60)} минут. Карточка {run.task_id} "
                 "и другие ждут, их не нужно перевыдавать. Исправьте причину на сервере. Об этой "
                 "причине сегодня больше не напишу.")
    except Exception as exc:  # из-за сообщения такт прогонов не останавливается
        log.warning("alert %s not posted: %s", message_id, type(exc).__name__)
