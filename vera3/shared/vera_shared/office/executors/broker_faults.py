"""Сбой сервера, а не карточки: временный возврат, пауза исполнителя или проекта, предел сбоев.

Кончилось место на диске или пропал аккаунт — так же кончится и следующий прогон. Поэтому карточка
возвращается по временной причине, а исполнитель не берёт новых, пока идёт пауза: она растёт от
сбоя к сбою до PAUSE_MAX и сбрасывается первым нормальным концом. Паузы живут в памяти: после
перезапуска их снова включит первая же такая ошибка. Сбои карточки считаются по базе."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import retry_repo
from vera_shared.office.executors.broker_alerts import alert_pause
from vera_shared.office.executors.broker_decline import quota_until
from vera_shared.office.executors.broker_progress import QUOTA_EXHAUSTED, RunOutcome
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder

DISK_FULL = "workspace_disk_full"
#: следующий прогон этого исполнителя кончится так же, каким бы ни был проект
EXECUTOR_FAULTS = frozenset({
    DISK_FULL, "sandbox_unavailable", "account_unavailable", "worker_lost", "route_disabled",
    "adapter_unavailable", "codex_auth_busy", "auth_failed", "service_unavailable",
    "model_unavailable", "billing_mode_refused"})
#: сломан каталог или настройка одного проекта, остальные работают. settings_refused бывает из-за
#: настроек агента, лежащих в репозитории
PROJECT_FAULTS = frozenset({
    "workspace_sync_failed", "workspace_lost", "workspace_not_allowed", "workspace_unconfigured",
    "settings_refused"})
#: прогон уже шёл и пропал: виновата может быть и сама карточка
LOST = frozenset({"worker_lost", "workspace_lost"})
#: сбоев сервера на одну карточку у всех исполнителей, пока её не вернёт человек
FAULT_LIMIT = 3
PAUSE_FIRST = timedelta(minutes=5)
PAUSE_MAX = timedelta(hours=1)
#: ключ паузы самого исполнителя; остальные ключи — проекты
WHOLE = "*"
OFFERED_AGAIN = "; a server fault, not this card: it will be offered again"


def fault_scope(outcome: RunOutcome, project: str) -> str | None:
    """Кого остановить: WHOLE, проект или никого (ошибка самой карточки)."""
    if outcome.kind != "failed":
        return None
    if outcome.error_class in EXECUTOR_FAULTS:
        return WHOLE
    return project if outcome.error_class in PROJECT_FAULTS else None


def server_side(outcome: RunOutcome, project: str) -> bool:
    """Прогон кончился не из-за карточки: сбой сервера или лимит подписки."""
    return outcome.out_of_quota or fault_scope(outcome, project) is not None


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
        время паузы её не растит, а его удачный конец не отменяет. Лимит подписки не говорит, цел
        ли сервер, и счёта не меняет."""
        if outcome.out_of_quota:
            return None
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


async def card_faults(run: ActiveRun, outcome: RunOutcome) -> int:
    """Который это сбой сервера на карточке; 0 — это не сбой. Считаются возвраты всех исполнителей
    из базы, без уже сделанной отметки о самом этом конце: завершение могло повториться."""
    if fault_scope(outcome, run.project_key) is None:
        return 0
    async with get_session() as s:
        return 1 + await retry_repo.returned_times(s, run.room, run.task_id,
                                                   ("host_fault", "run_lost"),
                                                   besides=run.fencing)


def temporary_return(run: ActiveRun, outcome: RunOutcome,
                     faults: int) -> tuple[str | None, str]:
    """(временная причина возврата или None, добавка к заметке) для карточки, идущей в open.
    faults — ответ card_faults: с FAULT_LIMIT карточка ждёт человека."""
    if outcome.out_of_quota:
        return "quota", ""  # прогон кончился или отменён с подтверждением: второго рядом не будет
    if outcome.kind == "cancelled" and (run.adopted or run.cancelled or run.stop_asked):
        return "busy", ""  # отменил сам Офис: при остановке или потере аренды
    if outcome.kind == "failed" and outcome.error_class == "workspace_busy":
        return "busy", ""
    if not faults:
        return None, ""
    code = "run_lost" if outcome.error_class in LOST else "host_fault"
    if faults >= FAULT_LIMIT:
        return code, (f"; the broker server failed {faults} times on this card, last "
                      f"{outcome.error_class}: it stays blocked until a person reopens it")
    return code, OFFERED_AGAIN


async def note_end(pauses: FaultPauses, who: LeaseHolder, run: ActiveRun) -> None:
    """После освобождения карточки: пауза и сообщение о её причине. Другая причина во время паузы
    паузу не меняет, но сообщение о ней уходит."""
    if (outcome := run.outcome) is None:
        return
    now, code = datetime.now(UTC), str(outcome.error_class)
    pauses.note(outcome, run.project_key, now)
    if code == QUOTA_EXHAUSTED:
        await alert_pause(who, run, code, quota_until(outcome.not_before, now), now)
    elif (scope := fault_scope(outcome, run.project_key)) is not None:
        await alert_pause(who, run, code, pauses.until(scope), now,
                          "" if scope == WHOLE else scope)
