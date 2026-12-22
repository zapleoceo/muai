"""Фейк порта BrokerJobs для тестов исполнителей брокера (вариант D)."""
from __future__ import annotations

from vera_shared.office.executors.broker_port import (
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
        self.checkout: dict[str, str] = {}

    async def capacity(self, capability: str) -> BrokerCapacity:
        if self.down:
            raise BrokerRefused("unavailable")
        if self.capacity_refusal:
            raise BrokerRefused(self.capacity_refusal)  # type: ignore[arg-type]
        return BrokerCapacity(capability, self.enabled, 2, 2 - self.free, self.waiting_quota,
                              self.free, self.projects)

    async def submit(self, req: BrokerRunRequest) -> int:
        if self.refuse_submit:
            raise BrokerRefused(self.refuse_submit)  # type: ignore[arg-type]
        self.submitted.append(req)
        run_id = 100 + len(self.submitted)
        self.queued[run_id], self._seq[run_id] = [], 0
        return run_id

    def emit(self, run_id: int, type_: str, **payload: object) -> None:
        self._seq[run_id] += 1
        self.queued[run_id].append(BrokerEvent(self._seq[run_id], type_, dict(payload)))

    async def events(self, run_id: int, after_seq: int) -> BrokerEvents:
        out = tuple(e for e in self.queued[run_id] if e.seq > after_seq)
        last = out[-1].seq if out else after_seq
        finished = any(e.type.startswith("run.") and e.type not in (
            "run.started", "run.waiting_quota") for e in out)
        return BrokerEvents(out, last, finished)

    async def cancel(self, run_id: int) -> None:
        self.cancelled.append(run_id)

    async def workspace_check(self, capability: str, project_key: str,
                              nonce: str) -> WorkspaceCheck:
        self.checked.append(project_key)
        if self.check_refusal:
            raise BrokerRefused(self.check_refusal)  # type: ignore[arg-type]
        return WorkspaceCheck(**{
            "project_key": project_key, "repo": "zapleoceo/muai", "branch": "master",
            "local_head": "a" * 40, "remote_head": "a" * 40, "nonce": nonce, **self.checkout})
