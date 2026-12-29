"""Сбой сервера, а не карточки: временный возврат, пауза исполнителя или проекта, предел сбоев.

Кончилось место на диске или пропал аккаунт — так же кончится и следующий прогон. Поэтому карточка
возвращается по временной причине, а исполнитель не берёт новых, пока идёт пауза: она растёт от
сбоя к сбою до PAUSE_MAX и сбрасывается первым нормальным концом. Паузы хранятся в
office_broker_pauses и переживают перезапуск. Сбои карточки считаются по базе."""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch import retry_repo, waits_repo
from vera_shared.office.executors.broker_alerts import alert_pause, alert_refused
from vera_shared.office.executors.broker_decline import named_reset, quota_until
from vera_shared.office.executors.broker_marks import unresolved
from vera_shared.office.executors.broker_progress import QUOTA_EXHAUSTED, RunOutcome
from vera_shared.office.executors.broker_returns import pickup_returns
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.registry.rows import naive_at

log = logging.getLogger(__name__)

DISK_FULL = "workspace_disk_full"
#: 403 на постановку: ключ или модель исполнителя, а не карточка
SUBMIT_DENIED = "submit_not_allowed"
#: исход submit_run, о котором узнаёт владелец → код сообщения
_REFUSED = {"refused:not_allowed": SUBMIT_DENIED, "refused:no_repo": "submit_no_repo",
            "policy_unavailable": "policy_unavailable"}
#: следующий прогон этого исполнителя кончится так же, каким бы ни был проект
EXECUTOR_FAULTS = frozenset({
    DISK_FULL, "sandbox_unavailable", "account_unavailable", "worker_lost", "route_disabled",
    "adapter_unavailable", "codex_auth_busy", "auth_failed", "service_unavailable",
    "model_unavailable", "billing_mode_refused", SUBMIT_DENIED})
#: сломан каталог или настройка одного проекта, остальные работают. settings_refused бывает из-за
#: настроек агента, лежащих в репозитории. workspace_busy: занятый проект заявка скрывает, поэтому
#: после паузы он не должен повторяться
PROJECT_FAULTS = frozenset({
    "workspace_sync_failed", "workspace_lost", "workspace_not_allowed", "workspace_unconfigured",
    "settings_refused", "workspace_busy"})
#: прогон уже шёл и пропал: виновата может быть и сама карточка
CLI_KILLED = "cli_killed"
LOST = frozenset({"worker_lost", "workspace_lost", CLI_KILLED})
#: сбоев сервера на одну карточку у всех исполнителей, пока её не вернёт человек
FAULT_LIMIT = 3
#: repeated started runs returning quota: escalate, never block the card
QUOTA_ALERT_LIMIT = 5
PAUSE_FIRST = timedelta(minutes=5)
PAUSE_MAX = timedelta(hours=1)
#: ключ паузы самого исполнителя; остальные ключи — проекты
WHOLE = "*"
BASE_MOVED_NOTE = "; следующий прогон начнёт с основной ветки и откроет новый PR со ссылкой на прошлый"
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
    return outcome.out_of_quota or killed(outcome) or fault_scope(outcome, project) is not None


def killed(outcome: RunOutcome) -> bool:
    """Процесс исполнителя убит снаружи, чаще всего из-за нехватки памяти. Память могла занять сама карточка:
    ждёт только она, а не исполнитель, и попыток у неё не больше FAULT_LIMIT."""
    return outcome.kind == "failed" and outcome.error_class == CLI_KILLED


class FaultPauses:
    """Паузы одного исполнителя."""

    def __init__(self) -> None:
        self._until: dict[str, datetime] = {}
        self._streak: dict[str, int] = {}

    def restore(self, pauses: dict[str, tuple[datetime, int]]) -> None:
        self._until = {scope: until for scope, (until, _) in pauses.items()}
        self._streak = {scope: streak for scope, (_, streak) in pauses.items() if streak}

    def dump(self) -> dict[str, tuple[datetime, int]]:
        """Пауза с её счётом: счёт нужен и после конца паузы, пока его не сбросит удачный прогон."""
        return {scope: (until, self._streak[scope]) for scope, until in self._until.items()
                if scope in self._streak}

    def held(self, now: datetime) -> frozenset[str]:
        return frozenset(key for key, until in self._until.items() if now < until)

    def until(self, scope: str) -> datetime:
        return self._until[scope]

    def note(self, outcome: RunOutcome, project: str, now: datetime) -> str | None:
        """Учитывает конец прогона; возвращает ключ начатой паузы. Сбой соседнего прогона во
        время паузы её не растит, а его удачный конец не отменяет. Лимит подписки не говорит, цел
        ли сервер, и счёта не меняет."""
        if outcome.out_of_quota or killed(outcome):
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
    """Который это сбой сервера или возврат по квоте; 0 — ни то ни другое. Считаются
    возвраты всех исполнителей из базы, без уже сделанной отметки о самом этом
    конце: завершение могло повториться."""
    if not server_side(outcome, run.project_key):
        return 0
    codes = ("quota",) if outcome.out_of_quota else ("host_fault", "run_lost")
    async with get_session() as s:
        offered = await retry_repo.returned_times(s, run.room, run.task_id, codes,
                                                  besides=run.fencing)
        picked = (await pickup_returns(s, run.room, run.task_id)).times(codes, besides=run.fencing)
        return 1 + offered + picked


def temporary_return(run: ActiveRun, outcome: RunOutcome,
                     faults: int) -> tuple[str | None, str]:
    """(временная причина возврата или None, добавка к заметке) для карточки, идущей в open.
    faults — ответ card_faults: только серверные сбои на FAULT_LIMIT требуют человека."""
    if outcome.out_of_quota:  # прогон кончился или отменён с подтверждением: второго рядом не будет
        return "quota", "; subscription capacity exhausted: it will be offered again"
    if outcome.kind == "cancelled" and (run.adopted or run.cancelled or run.stop_asked):
        return "busy", ""  # отменил сам Офис: при остановке или потере аренды
    if run.base_moved:
        return "busy", BASE_MOVED_NOTE
    if not faults:
        if outcome.kind == "failed" and run.resumed:  # сессия могла не подняться: дальше с чистого листа
            return "run_lost", "; it continued an interrupted session, the next run starts afresh"
        return None, ""
    code = "run_lost" if outcome.error_class in LOST else "host_fault"
    if faults >= FAULT_LIMIT and killed(outcome):
        return code, (f"; процесс исполнителя убит, это сбой №{faults} на карточке, вероятно не хватает памяти: "
                      "карточка остановлена, пока её не вернёт человек")
    if faults >= FAULT_LIMIT:
        return code, (f"; the broker server failed {faults} times on this card, last "
                      f"{outcome.error_class}: it stays blocked until a person reopens it")
    return code, OFFERED_AGAIN


async def _keep_reset(who: LeaseHolder, outcome: RunOutcome, now: datetime) -> None:
    """Названный сброс — в базу: ожидание до него не идёт в счёт предела автоподбора."""
    if (until := named_reset(outcome.not_before, now)) is None:
        return
    try:
        async with get_session() as s:
            waits_repo.record_quota_pause(s, who.instance_id, naive_at(now), naive_at(until))
            await s.commit()
    except Exception as exc:  # без записи пауза считается ожиданием, как обычная занятость
        log.warning("%s: quota pause not recorded: %s", who.principal, type(exc).__name__)


async def note_end(pauses: FaultPauses, who: LeaseHolder, run: ActiveRun) -> None:
    """После освобождения карточки: пауза и сообщение о её причине. Другая причина во время паузы
    паузу не меняет, но сообщение о ней уходит."""
    if (outcome := run.outcome) is None:
        return
    now, code = datetime.now(UTC), str(outcome.error_class)
    pauses.note(outcome, run.project_key, now)
    if outcome.out_of_quota:  # у run.waiting_quota своего кода ошибки нет
        await _keep_reset(who, outcome, now)
        await alert_pause(who, run, QUOTA_EXHAUSTED, quota_until(outcome.not_before, now), now)
    elif (scope := fault_scope(outcome, run.project_key)) is not None:
        await alert_pause(who, run, code, pauses.until(scope), now,
                          "" if scope == WHOLE else scope)


async def note_refusal(pauses: FaultPauses, who: LeaseHolder, room: str, task_id: str,
                       project: str, result: str) -> None:
    """После отказа в постановке: сообщение, а на 403 ещё и пауза исполнителя, иначе тот же отказ
    получила бы каждая следующая карточка."""
    if (code := _REFUSED.get(result)) is None:
        return
    now = datetime.now(UTC)
    until: datetime | None = None
    if code == SUBMIT_DENIED:
        pauses.note(RunOutcome("failed", "", error_class=code), project, now)
        until = pauses.until(WHOLE)
    async with get_session() as s:
        run_open = await unresolved(s, room, task_id)
    await alert_refused(who, room, task_id, project, code, now, until, run_open=run_open)
