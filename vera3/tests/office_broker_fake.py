"""Фейк порта BrokerJobs для тестов исполнителей брокера (вариант D)."""
from __future__ import annotations

from vera_shared.office.executors.broker_port import (
    BrokerAccount,
    BrokerCapacity,
    BrokerEvent,
    BrokerEvents,
    BrokerRefused,
    BrokerRunRequest,
    WorkspaceCheck,
)


class FakeBroker:
    def __init__(self, *, free: int = 1, waiting_quota: int = 0,
                 projects: frozenset[str] = frozenset({"office"}), enabled: bool = True) -> None:
        self.free, self.waiting_quota, self.projects, self.enabled = (
            free, waiting_quota, projects, enabled)
        self.down = False
        self.capacity_refusal: str | None = None
        self.refuse_submit: str | None = None
        self.submitted: list[BrokerRunRequest] = []
        self.cancelled: list[int] = []
        self.queued: dict[int, list[BrokerEvent]] = {}
        self._seq: dict[int, int] = {}
        self.checked: list[str] = []
        self.check_refusal: str | None = None
        self.check_retry_after: int | None = None
        self.events_refusal: str | None = None
        self.ends_on_cancel = True
        self.lose_answer = False
        self.keeps_sessions = True  # False — 400 на session_id, прогон не создан
        self._keys: dict[str, tuple[int, BrokerRunRequest]] = {}
        self.checkout: dict[str, str] = {}
        #: None — как старый брокер без поля account
        self.account: BrokerAccount | None = None
        self.capacity_calls = 0
        self.path_reservations = False
        self.catalog: tuple[str, ...] | None = ()  # None: не отвечает
        self.forbidden_models: set[str] = set()

    async def capacity(self, capability: str) -> BrokerCapacity:
        self.capacity_calls += 1
        if self.down:
            raise BrokerRefused("unavailable")
        if self.capacity_refusal:
            raise BrokerRefused(self.capacity_refusal)  # type: ignore[arg-type]
        return BrokerCapacity(capability, self.enabled, 2, 2 - self.free, self.waiting_quota,
                              self.free, self.projects, self.account, self.path_reservations)

    async def models(self) -> tuple[str, ...]:
        if self.catalog is None:
            raise BrokerRefused("unavailable")
        return self.catalog

    async def submit(self, req: BrokerRunRequest) -> int:
        if req.model in self.forbidden_models:
            raise BrokerRefused("not_allowed")
        if self.refuse_submit:
            raise BrokerRefused(self.refuse_submit)  # type: ignore[arg-type]
        if req.idempotency_key in self._keys:  # как брокер: тот же ключ и текст — тот же прогон
            run_id, first = self._keys[req.idempotency_key]
            if req != first:
                raise BrokerRefused("busy", key_conflict=True)  # 409: ключ уже занят другим заданием
            return run_id
        if req.session_id and not self.keeps_sessions:
            raise BrokerRefused("unavailable", no_run=True)
        self.submitted.append(req)
        run_id = 100 + len(self.submitted)
        self._keys[req.idempotency_key] = (run_id, req)
        self.queued[run_id], self._seq[run_id] = [], 0
        if self.lose_answer:
            raise BrokerRefused("unavailable")
        return run_id

    def emit(self, run_id: int, type_: str, **payload: object) -> None:
        self._seq[run_id] += 1
        self.queued[run_id].append(BrokerEvent(self._seq[run_id], type_, dict(payload)))

    async def events(self, run_id: int, after_seq: int) -> BrokerEvents:
        if self.events_refusal:
            raise BrokerRefused(self.events_refusal)  # type: ignore[arg-type]
        out = tuple(e for e in self.queued[run_id] if e.seq > after_seq)
        last = out[-1].seq if out else after_seq
        finished = any(e.type.startswith("run.") and e.type not in (
            "run.started", "run.waiting_quota") for e in out)
        return BrokerEvents(out, last, finished)

    async def cancel(self, run_id: int) -> None:
        """Брокер отвечает 200 и на отмену законченного прогона, итог при этом не меняется."""
        self.cancelled.append(run_id)
        ended = {"run.completed", "run.failed", "run.cancelled", "run.timed_out"}
        if self.ends_on_cancel and not ended & {e.type for e in self.queued[run_id]}:
            self.emit(run_id, "run.cancelled")

    async def workspace_check(self, capability: str, project_key: str,
                              nonce: str) -> WorkspaceCheck:
        self.checked.append(project_key)
        if self.check_refusal:
            raise BrokerRefused(self.check_refusal,  # type: ignore[arg-type]
                                self.check_retry_after)
        return WorkspaceCheck(**{
            "project_key": project_key, "repo": "zapleoceo/muai", "branch": "master",
            "local_head": "a" * 40, "remote_head": "a" * 40, "nonce": nonce, **self.checkout})
