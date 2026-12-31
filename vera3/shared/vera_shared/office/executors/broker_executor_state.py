"""Состояние серверного исполнителя брокера (`BrokerExecutor`, broker_adapter.py) и его пределы.

Здесь поля исполнителя, последний ответ брокера о ёмкости, предел прогонов и запись пауз. Остальное
разнесено по обязанностям: регистрация, заявка и пробы — broker_hello.py, отчёт об учётке —
broker_account_report.py, оферы, самоподбор и постановка прогона — broker_intake.py."""
from __future__ import annotations

import time
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from vera_shared.office.executors.broker_access import WorkspaceChecks
from vera_shared.office.executors.broker_claim import EmptyClaim
from vera_shared.office.executors.broker_config import BrokerWorker, configured_access
from vera_shared.office.executors.broker_evidence import DiscardEvidence, WorkspaceEvidenceSink
from vera_shared.office.executors.broker_faults import FaultPauses
from vera_shared.office.executors.broker_port import BrokerAccount, BrokerCapacity, BrokerJobs
from vera_shared.office.executors.broker_quota import Login
from vera_shared.office.executors.broker_reservations import UNGATED, Admission
from vera_shared.office.executors.broker_run_state import ActiveRun, LeaseHolder
from vera_shared.office.executors.broker_run_store import QUOTA, save_pauses
from vera_shared.office.executors.broker_scale import ScaleBoard
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry.refusals import HelloRequired

if TYPE_CHECKING:
    from vera_shared.office.executors.broker_account_report import AccountKey

#: журнал исполнителя пишется под прежним именем модуля, из какой бы части он ни шёл
LOGGER = "vera_shared.office.executors.broker_adapter"
#: как часто сверяется список свободных проектов брокера; пишется он только при изменении
CLAIM_EVERY_S = 10.0


class ExecutorState:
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
        """Каждый ответ capacity обновляет учётку: брокер без поля даёт None. Проекты, которые не
        отмечены в Студии, для исполнителя заняты: ни оферов, ни самоподбора."""
        if self.worker.capability == "agent:opencode":
            # Fail closed until the Broker explicitly proves this developer lane, not chat capacity.
            if (self._board is None or not self._board.gated_for(self)
                    or not cap.opencode_developer_ready or cap.account is None
                    or cap.account.account_id != self.worker.account_id):
                cap = replace(cap, enabled=False, free=0, projects=frozenset())
            else:
                cap = replace(cap, slots=min(cap.slots, 1), free=min(cap.free, max(0, 1 - cap.in_flight)))
        if self.worker.projects is not None:
            cap = replace(cap, projects=cap.projects & self.worker.projects)
        self._account, self._account_at = cap.account, time.monotonic()
        self._capacity, self._capacity_at = cap, datetime.now(UTC)
        return cap

    # --- что читает расчёт числа прогонов (broker_scale_plan.Scaled) ---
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

    def _held(self) -> LeaseHolder:
        if self.holder is None:
            raise HelloRequired
        return self.holder

    def _paused(self) -> bool:
        return self._quota_until is not None and datetime.now(UTC) < self._quota_until

    async def _save_pauses(self) -> None:
        pauses = self._faults.dump()
        if self._quota_until is not None:
            pauses[QUOTA] = (self._quota_until, 0)
        await save_pauses(self.worker.principal, self.worker.account_id, pauses)
