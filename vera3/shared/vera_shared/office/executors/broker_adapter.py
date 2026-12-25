"""Исполнитель Офиса поверх одного воркера AIbroker (вариант D, владелец 13.12).

Сервер сам регистрирует экземпляр аренды (register_instance) и исполнителя
(office_hello) под отдельным принципалом `broker-*`, держит его живым вызовами сервисов
в процессе (без MCP), отвечает на пробы живости, пока брокер отвечает, сам берёт карточки проектов
OFFICE_SELF_PICKUP (broker_pickup.py), а в остальных проектах берёт оферы
через тот же CAS office_accept — только при свободной ёмкости профиля брокера, иначе
office_decline busy/quota. Доступ к проекту по-прежнему решает ProjectAccess
(в проде NoVerifiedAccess — accept отвечает not_allowed)."""
from __future__ import annotations

import logging
import time
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.accept import office_accept, office_decline
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_access import WorkspaceChecks
from vera_shared.office.executors.broker_account_store import save_broker_account
from vera_shared.office.executors.broker_claim import CLOSED, NO_ROOM, EmptyClaim
from vera_shared.office.executors.broker_config import (
    HOST_NAME,
    BrokerWorker,
    configured_access,
)
from vera_shared.office.executors.broker_decline import (
    capacity_decline,
    quota_until,
    refusal_decline,
)
from vera_shared.office.executors.broker_evidence import DiscardEvidence, WorkspaceEvidenceSink
from vera_shared.office.executors.broker_faults import (
    WHOLE,
    FaultPauses,
    note_end,
    note_refusal,
)
from vera_shared.office.executors.broker_pickup import pick_task, still_allowed
from vera_shared.office.executors.broker_port import (
    BrokerAccount,
    BrokerCapacity,
    BrokerJobs,
    BrokerRefused,
)
from vera_shared.office.executors.broker_quota import Login
from vera_shared.office.executors.broker_repo import (
    OfferedTask,
    Submission,
    offered_task,
    open_submission,
)
from vera_shared.office.executors.broker_reservations import UNGATED, Admission, offered_mark
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_run_store import (
    QUOTA,
    erase_ended,
    left_runs,
    load_pauses,
    save_pauses,
    take_over,
)
from vera_shared.office.executors.broker_runs import pump_run, release_run, report
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.executors.broker_stop import stop_runs
from vera_shared.office.executors.broker_submit import submit_run
from vera_shared.office.ports.executor import DeclineReason, NotAllowed, OfferLost
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import enrollment, probing
from vera_shared.office.registry.passport import Profile, UsageReport, office_report
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.office.self_pickup import self_pickup_projects
from vera_shared.room.lease_instances import StaleInstance, register_instance
from vera_shared.room.personal import is_personal

log = logging.getLogger(__name__)

MACHINE = "server"
#: как часто сверяется список свободных проектов брокера; пишется он только при изменении
CLAIM_EVERY_S = 10.0
#: как часто свободный исполнитель сам смотрит в очередь (OFFICE_SELF_PICKUP)
PICK_EVERY_S = 15.0
#: лимиты учётки брокера пишутся не чаще отчёта паспорта, если процент не менялся
ACCOUNT_REPORT_EVERY_S = 30 * 60.0
#: ответ брокера для других процессов; чаще CAPACITY_FRESH, иначе он устаревал бы между записями
STORE_EVERY_S = 20.0
LIMITS_SOURCE = "broker_spend"
#: лимиты неизвестны: причина брокера → limits_source (колонка на 16 знаков)
UNKNOWN_SOURCES = {"login_unconfirmed": "broker_login", "not_measured": "broker_unread",
                   "provider_no_data": "broker_no_data"}
#: office_executors.max_parallel: CHECK BETWEEN 1 AND 16
HELLO_PARALLEL_MAX = 16

AccountKey = tuple[str, str | None, tuple[tuple[str, float, str], ...], str | None]


def account_key(account: BrokerAccount | None) -> AccountKey | None:
    """Что меняет отчёт сразу: учётка, тариф, процент и срок сброса окон, причина их отсутствия."""
    if account is None:
        return None
    return (account.account_id, account.plan,
            tuple((w.window, w.percent_used, w.resets_at) for w in account.quota_windows),
            account.quota_unknown)


def account_limits(account: BrokerAccount | None) -> list[dict[str, Any]] | None:
    """Окна для UsageReport.limits в форме самоотчёта сессии; окон нет — None."""
    if account is None or not account.quota_windows:
        return None
    return [{"window": w.window, "percent_used": w.percent_used, "resets_at": w.resets_at,
             "measured_at": w.measured_at} for w in account.quota_windows]


def limits_source(account: BrokerAccount | None) -> str:
    """broker_spend, когда окна есть; иначе почему их нет, без причины брокера — unknown."""
    if account is None:
        return "unknown"
    if account.quota_windows:
        return LIMITS_SOURCE
    return UNKNOWN_SOURCES.get(account.quota_unknown or "", "unknown")


def account_profile(worker: BrokerWorker, account: BrokerAccount | None) -> Profile:
    """Профиль hello и отчёта: тариф и имя учётки — из брокера, email не заполняется."""
    return Profile(model={"declared": worker.model}, hardware={"name": HOST_NAME},
                   plan=account.plan if account else None,
                   broker_account=account.account_id if account else None)


class BrokerExecutor:
    def __init__(self, worker: BrokerWorker, broker: BrokerJobs, *,
                 access: ProjectAccess | None = None,
                 evidence: WorkspaceEvidenceSink | None = None,
                 checks: WorkspaceChecks | None = None,
                 board: ScaleBoard | None = None) -> None:
        self.worker, self._broker = worker, broker
        self._board = board
        self._capacity: BrokerCapacity | None = None
        self._announced = worker.max_parallel
        self._access = access if access is not None else configured_access()
        self._evidence = evidence or DiscardEvidence()
        self._checks = checks
        self.holder: LeaseHolder | None = None
        self.runs: dict[tuple[str, str], ActiveRun] = {}
        self._quota_until: datetime | None = None
        self._faults = FaultPauses()
        self._claimed: frozenset[str] = frozenset()
        self._claim_at = 0.0
        self._pick_at = 0.0
        self._adopt_at = 0.0
        self._empty = EmptyClaim(worker.principal)
        self._account: BrokerAccount | None = None
        self._account_at = float("-inf")
        self._capacity_at: datetime | None = None
        self._reported: AccountKey | None = None
        self._reported_at = float("-inf")
        self._stored: BrokerAccount | None = None
        self._stored_at = float("-inf")

    def _seen(self, cap: BrokerCapacity) -> BrokerCapacity:
        """Каждый ответ capacity обновляет учётку: брокер без поля даёт None."""
        self._account, self._account_at = cap.account, time.monotonic()
        self._capacity, self._capacity_at = cap, datetime.now(UTC)
        return cap

    # --- что читает расчёт числа прогонов (broker_scale.Scaled) ---
    @property
    def principal(self) -> str:
        return self.worker.principal

    @property
    def login(self) -> Login:
        return self.worker.capability.removeprefix("agent:"), self.worker.account_id

    @property
    def static_parallel(self) -> int:
        return self.worker.max_parallel

    @property
    def active(self) -> int:
        return len(self.runs)

    @property
    def last_capacity(self) -> BrokerCapacity | None:
        return self._capacity

    @property
    def capacity_at(self) -> datetime | None:
        return self._capacity_at

    @property
    def last_account(self) -> BrokerAccount | None:
        return self._account

    def parallel(self) -> int:
        """Сколько прогонов может идти сейчас: без расчёта — /n из OFFICE_BROKER_EXECUTORS.
        Меньше идущих — только «новых не брать»: идущие прогоны не прерываются."""
        return self.worker.max_parallel if self._board is None else self._board.limit(self)

    def _full(self) -> bool:
        return not self._resumes() and len(self.runs) >= self.parallel()

    def _resumes(self) -> bool:
        return self._board is not None and self._board.resumes(self.principal)

    def _admission(self) -> AbstractAsyncContextManager[Admission]:
        """Допуск нового прогона: аренда карточки берётся внутри блока (broker_scale.py)."""
        return nullcontext(UNGATED) if self._board is None else self._board.admission(self)

    async def register(self) -> dict[str, Any]:
        w = self.worker
        pauses = await load_pauses(w.principal, w.account_id)
        self._quota_until = pauses.pop(QUOTA, (None, 0))[0]
        self._faults.restore(pauses)
        issued = await register_instance(principal=w.principal, label=w.display_name,
                                         client_info={"runtime": w.runtime, "account": w.account_id})
        self.holder = LeaseHolder(w.principal, issued["instance"], issued["instance_id"],
                                  issued["epoch"], w.capability)
        self._reported, self._reported_at = None, float("-inf")  # новая эпоха — лимиты пусты
        self._stored_at = float("-inf")
        self._adopt_at = 0.0
        if self._board is not None and self._board.gated and self._capacity is None:
            with suppress(BrokerRefused):  # без ёмкости места нет, и первая заявка вышла бы пустой
                self._seen(await self._broker.capacity(w.capability))
        return await self._hello()

    async def _hello(self, free: frozenset[str] | None = None) -> dict[str, Any]:
        w, h = self.worker, self._held()
        projects = self._claimed = await self._projects() if free is None else free
        self._claim_at = time.monotonic() + CLAIM_EVERY_S
        self._announced = self._hello_parallel()
        return await enrollment.office_hello(w.principal, h.instance, enrollment.HelloClaim(
            w.runtime, MACHINE, w.account_id, tuple(sorted(projects)), self._announced,
            profile=account_profile(w, self._account)))

    def _hello_parallel(self) -> int:
        """Диспетчер сверяет живые аренды с этим числом; в базе оно от 1 до 16. Ноль не
        объявляется: без места заявка и так пустая, оферов нет. Свой незакрытый прогон доводится и без места."""
        return max(1, min(HELLO_PARALLEL_MAX, self.parallel() + self._resumes()))

    async def sync_account(self) -> bool:
        """Учётка и окна лимитов брокера → office_report (limits_source=broker_spend).

        Пишется при смене учётки, тарифа, процента или срока сброса, а при тех же значениях —
        не чаще ACCOUNT_REPORT_EVERY_S. Брокер без поля account ничего не пишет; пропавшие окна
        пишутся один раз как limits=None, чтобы прежние значения не выглядели свежими.
        Ёмкость читается сама, если на этом круге её не читали (все слоты заняты, пауза).
        True — отчёт записан."""
        now = time.monotonic()
        if now - self._account_at >= CLAIM_EVERY_S:
            try:
                self._seen(await self._broker.capacity(self.worker.capability))
            except BrokerRefused:
                return False  # брокер молчит: прежний отчёт остаётся, новых сведений нет
        key = account_key(self._account)
        changed = key != self._reported
        if not changed and (key is None or not key[2]
                            or now - self._reported_at < ACCOUNT_REPORT_EVERY_S):
            return False
        h = self._held()
        try:
            await office_report(h.principal, h.instance, UsageReport(
                profile=account_profile(self.worker, self._account),
                limits=account_limits(self._account),
                limits_source=limits_source(self._account)))
        except Exception as exc:  # отчёт — справка: такт прогонов важнее, повтор на следующем
            log.warning("%s: broker account not reported: %s", h.principal, type(exc).__name__)
            return False
        self._reported, self._reported_at = key, now
        return True

    async def _store_account(self) -> None:
        """Ответ брокера — в базу для сервера MCP (broker_account_store.py), только при расчёте.
        Молчащий брокер ничего не обновляет: запись сама становится устаревшей."""
        at, now = self._capacity_at, time.monotonic()
        if (self._board is None or self._board.mode == "off" or at is None
                or self._account_at <= self._stored_at
                or (self._account == self._stored and now - self._stored_at < STORE_EVERY_S)):
            return
        h = self._held()
        try:
            await save_broker_account(h.principal, h.instance, self.login, self._account, at)
        except Exception as exc:  # запись для других процессов: такт прогонов важнее
            log.warning("%s: broker answer not stored: %s", h.principal, type(exc).__name__)
            return
        self._stored, self._stored_at = self._account, now

    def _held(self) -> LeaseHolder:
        if self.holder is None:
            raise HelloRequired
        return self.holder

    async def _free(self) -> frozenset[str]:
        """Незанятые проекты, по которым бывают оферы: заявка вмещает не больше 32. На паузе,
        у выключенного профиля и без свободного слота — ни одного: диспетчер не тратит раунды и
        повторы карточки. О заявке, долго пустой не из-за своих прогонов и пауз, узнаёт владелец."""
        now = datetime.now(UTC)
        held = self._faults.held(now)
        if self._paused() or WHOLE in held or self._full():
            await self._empty.note(None, now)
            return frozenset()
        try:
            cap = self._seen(await self._broker.capacity(self.worker.capability))
        except BrokerRefused as exc:
            await self._empty.note(exc.code, now)
            if exc.code in CLOSED:
                return frozenset()
            raise
        if not cap.enabled:
            await self._empty.note("disabled", now)
            return frozenset()
        free = (cap.projects & executor_projects()) - held if cap.free > 0 else frozenset()
        await self._empty.note(None if free or held or self.runs else NO_ROOM, now)
        return free

    def _paused(self) -> bool:
        return self._quota_until is not None and datetime.now(UTC) < self._quota_until

    async def _projects(self) -> frozenset[str]:
        try:
            return await self._free()
        except BrokerRefused:
            return frozenset()

    async def _refresh_claim(self) -> None:
        """Диспетчер не предлагает карточки занятого проекта, поэтому заявка должна быть свежей."""
        if time.monotonic() < self._claim_at:
            return
        self._claim_at = time.monotonic() + CLAIM_EVERY_S
        try:
            free = await self._free()
        except BrokerRefused:
            return  # прежняя заявка: брокер не ответил, а не занял проекты
        if free != self._claimed or self._hello_parallel() != self._announced:
            await self._hello(free)
        await self.sync_account()

    async def tick(self) -> dict[str, Any]:
        if self.holder is None:
            await self.register()
        try:
            waited = await probing.office_wait(self.worker.principal, self._held().instance)
        except StaleInstance:
            await self.register()
            return {"status": "reregistered"}
        except HelloRequired:
            await self._hello()
            return {"status": "rehello"}
        if self._checks is not None:
            self._checks.poke(self._held())
        for probe in waited["probes"]:
            await self._answer(probe)
        await self._adopt()
        for offer in waited["offers"]:
            await self.consider(offer)
        await self.pump()
        await self._refresh_claim()
        await self._pick()
        await self._store_account()
        return waited

    async def _adopt(self) -> None:
        """Прогоны остановленного цикла этого исполнителя: они идут у брокера, их надо довести."""
        if time.monotonic() < self._adopt_at:
            return
        self._adopt_at = time.monotonic() + CLAIM_EVERY_S
        h = self._held()
        await erase_ended()
        for key, previous in await left_runs(h.principal, h.instance_id):
            if (run := await take_over(h, key, previous)) is not None:
                self.runs[(run.room, run.task_id)] = run
                self._claim_at = 0.0

    async def _save_pauses(self) -> None:
        pauses = self._faults.dump()
        if self._quota_until is not None:
            pauses[QUOTA] = (self._quota_until, 0)
        await save_pauses(self.worker.principal, self.worker.account_id, pauses)

    async def _answer(self, probe: dict[str, Any]) -> None:
        try:
            self._seen(await self._broker.capacity(self.worker.capability))
        except BrokerRefused as exc:
            log.warning("%s: broker capacity refused (%s), probe left to expire",
                        self.worker.principal, exc.code)
            return
        await probing.office_probe_result(self.worker.principal, self._held().instance,
                                          probe["probe_id"], probe["challenge"])

    async def _decline(self, offer_id: str, epoch: int, reason: DeclineReason) -> str:
        try:
            await office_decline(self.worker.principal, self._held().instance, offer_id, epoch,
                                 reason)
        except OfferLost:  # брокер отвечал дольше срока офера: такт прогонов важнее
            log.info("%s: offer %s expired before the decline", self.worker.principal, offer_id)
        return reason

    async def consider(self, offer: dict[str, Any]) -> str:
        w, h = self.worker, self._held()
        offer_id, epoch = offer["offer_id"], offer["offer_epoch"]
        if self._paused():
            # an Office cancel frees the broker slot, so its capacity no longer shows the limit
            return await self._decline(offer_id, epoch, "quota")
        if WHOLE in (held := self._faults.held(datetime.now(UTC))):
            return await self._decline(offer_id, epoch, "disabled")
        try:
            cap = self._seen(await self._broker.capacity(w.capability))
            cap = replace(cap, projects=cap.projects - held)
            # при расчёте место проверяет допуск ниже: по свежим резервам и под блокировкой
            gated = self._board is not None and self._board.gated
            limit = len(self.runs) + 1 if gated else self.parallel()
            reason = capacity_decline(cap, len(self.runs), limit, executor_projects())
        except BrokerRefused as exc:
            log.warning("%s: capacity refused (%s), offer %s declined", w.principal,
                        exc.code, offer_id)
            reason = refusal_decline(exc.code)
        if reason is not None:
            self._claim_at = 0.0
            return await self._decline(offer_id, epoch, reason)
        async with self._admission() as room:
            if room != UNGATED and not room.admits(await offered_mark(h.instance_id, offer_id)):
                self._claim_at = 0.0
                return await self._decline(offer_id, epoch, "busy")
            try:
                acc = await office_accept(w.principal, h.instance, offer_id, epoch,
                                          access=self._access)
            except (OfferLost, NotAllowed) as exc:
                log.info("%s: offer %s not taken: %s", w.principal, offer_id, type(exc).__name__)
                return "lost"
        async with get_session() as s:  # задачу читаем только после подтверждённого accept
            task = await offered_task(s, h.instance_id, offer_id)
            prior = await open_submission(s, task) if task is not None else None
        run = ActiveRun(task.room if task else "main", acc.task_id, acc.fencing_token, run_id=0)
        # проект может быть занят прежним прогоном самой карточки: сначала разбирается он
        if task is None or (prior is None
                            and project_key_or_none(task.project) not in cap.projects):
            self._claim_at = 0.0
            await release_run(h, run, "open", "checkpoint: no broker workspace for the project",
                              "busy")
            return "no_workspace"
        if (task.room != "main" or task.project != acc.project
                or is_personal(task)):
            await release_run(h, run, "blocked", "checkpoint: check broker project and room")
            return "out_of_scope"
        return await self._submit(task, acc.fencing_token, prior, room)

    async def _pick(self) -> str | None:
        """Берёт карточку сам, без офера; None — брать нечего или исполнитель занят."""
        w, h, now = self.worker, self._held(), datetime.now(UTC)
        held = self._faults.held(now)
        if (time.monotonic() < self._pick_at or self._paused() or WHOLE in held
                or self._full() or not self_pickup_projects()):
            return None
        self._pick_at = time.monotonic() + PICK_EVERY_S
        try:
            cap = self._seen(await self._broker.capacity(w.capability))
        except BrokerRefused as exc:
            log.warning("%s: capacity refused (%s), no pickup", w.principal, exc.code)
            return None
        if not cap.enabled or cap.free <= 0 or self._full():  # расчёт по свежей ёмкости
            return None
        async with self._admission() as room:
            picked = await pick_task(h, cap.projects - held, self._access, admission=room)
        if picked is None:
            return None
        result = await self._submit(picked.task, picked.fencing, picked.prior, room)
        if result in ("accepted", "adopted"):
            self._pick_at = 0.0  # свободный слот может остаться: следующий такт проверит сразу
        return result

    async def _submit(self, task: OfferedTask, fencing: int, prior: Submission | None,
                      room: Admission) -> str:
        w, h = self.worker, self._held()
        # прежняя аренда истекла, пока такт стоял: прогон доводится под новой
        self.runs.pop((task.room, task.task_id), None)
        self._claim_at = 0.0
        result, run = await submit_run(h, w, self._broker, task, fencing, prior,
                                       may_start=(room.fresh if prior is None else
                                                  room.resubmits(task.room, task.task_id)),
                                       recheck=self._recheck)
        if run is not None:
            self.runs[(task.room, task.task_id)] = run
        if result not in ("accepted", "adopted"):
            await note_refusal(self._faults, h, task.room, task.task_id,
                               project_key_or_none(task.project) or "", result)
            await self._save_pauses()
        elif run is not None:
            try:
                await report(h, run, f"broker: прогон {run.run_id} поставлен ({w.capability})"
                                    f"{run.pick.note if run.pick else ''}")
            except Exception as exc:  # прогон учтён: такт сам сверит аренду
                log.warning("start of run %s not reported: %s", run.run_id, type(exc).__name__)
        return result

    async def _recheck(self, task: OfferedTask, project: str,
                       again: bool) -> DeclineReason | None:
        """Перед самой постановкой, только при расчёте: ёмкость читается заново, и причина не
        ставить прогон возвращается. again — прогон того же ключа, его проект может быть занят им."""
        if self._board is None or not self._board.gated:
            return None
        try:
            cap = self._seen(await self._broker.capacity(self.worker.capability))
        except BrokerRefused as exc:
            return refusal_decline(exc.code)
        if not cap.enabled or not await still_allowed(self._held(), task.room, project,
                                                        self._access):
            return "disabled"
        if self._paused():
            return "quota"
        if project not in cap.projects and not again:
            return "busy"
        return None if await self._board.confirm(self, task.room, task.task_id) else "busy"

    async def pump(self) -> None:
        h = self._held()
        for key, run in list(self.runs.items()):
            try:
                done = await pump_run(h, self._broker, run, self._evidence)
            except Exception as exc:  # the run keeps its outcome; other runs still move
                log.warning("%s: run %s not settled (%s), will retry", h.principal, run.run_id,
                            type(exc).__name__)
                continue
            if run.outcome is not None and run.outcome.out_of_quota:
                until = quota_until(run.outcome.not_before, datetime.now(UTC))
                # соседний прогон без срока не сокращает уже названный
                self._quota_until = max(until, self._quota_until or until)
            if done and run.followed_by is not None:
                self.runs[key] = run.followed_by
            elif done:
                del self.runs[key]
                self._claim_at = self._pick_at = 0.0
                await note_end(self._faults, h, run)
                await self._save_pauses()

    async def stop(self, *, cancel: bool = False) -> None:
        """Прогоны остаются у брокера, их подхватит следующий цикл. cancel — исполнителя убрали из
        настройки: подхватить некому, прогоны отменяются и освобождаются с настоящим итогом."""
        if self.holder is None:
            return
        if self._checks is not None:
            await self._checks.close()
        h = self.holder
        if cancel:
            await stop_runs(h, self._broker, list(self.runs.values()))
        self.runs.clear()
        await enrollment.office_state(h.principal, h.instance, "offline", "ok", None)
