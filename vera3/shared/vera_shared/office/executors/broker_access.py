"""Доказательство доступа исполнителя брокера к проекту — без прогона и без модели.

Office выдаёт nonce под привязку, которую заполняет сам (PgAccessProbes.issue: запись
workspace владельца, текущий допуск, экземпляр и эпоха). Брокер обновляет каталог проекта
своим ключом и отвечает, какой репозиторий в нём лежит. Ответ засчитывается, только если
репозиторий совпал с записью владельца. Заявка исполнителя о проектах здесь не участвует.

Отказ проверки снимает прежнее подтверждение. Исключение — проверка не проводилась: каталог
занят прогоном (409) или брокер ограничил частоту (429). Тогда оно доживает свой срок.
Срок ожидания (504) — тоже отказ: брокер докачивает репозиторий, доказательства ещё нет,
проверка повторится. Записи workspace и допуски здесь не создаются."""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from vera_shared.db.engine import get_session
from vera_shared.office.dispatch.canary import executor_projects
from vera_shared.office.executors.broker_config import ACCESS_ROOM
from vera_shared.office.executors.broker_port import BrokerJobs, BrokerRefused, WorkspaceCheck
from vera_shared.office.executors.broker_run_state import LeaseHolder
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import access_repo as repo
from vera_shared.office.registry.access_contract import AccessChallenge, AttestationRejected
from vera_shared.office.registry.access_probes import PgAccessProbes, ProbeAnswer
from vera_shared.office.routing import policy_repo

log = logging.getLogger(__name__)

PROOF_TTL = timedelta(minutes=45)
RENEW_BEFORE = timedelta(minutes=15)
RETRY_AFTER = timedelta(minutes=2)
ROUND_EVERY = timedelta(seconds=30)
NOT_CHECKED = frozenset({"busy", "quota"})
_SHA = re.compile(r"[0-9a-f]{40}")


def check_problem(challenge: AccessChallenge, seen: WorkspaceCheck) -> str | None:
    """Почему ответ брокера не доказывает доступ; None — доказывает."""
    if not hmac.compare_digest(seen.nonce.encode(), challenge.nonce.encode()):
        return "wrong_nonce"
    if seen.project_key != challenge.binding.project_key:
        return "wrong_project"
    if seen.repo.casefold() != challenge.binding.repo:
        return "wrong_repo"
    if not _SHA.fullmatch(seen.local_head) or seen.local_head != seen.remote_head:
        return "stale_checkout"
    return None


class WorkspaceChecks:
    """Проверки одного исполнителя. Идут отдельной задачей: такт прогонов их не ждёт."""

    def __init__(self, broker: BrokerJobs, access: ProjectAccess, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._broker, self._access, self._clock = broker, access, clock
        self._task: asyncio.Task[None] | None = None
        self._next_round: datetime | None = None
        self._retry_at: dict[tuple[str, str], datetime] = {}
        self._said: dict[str, str] = {}

    def poke(self, who: LeaseHolder) -> None:
        now = self._clock()
        if (self._task is not None and not self._task.done()) or (
                self._next_round is not None and now < self._next_round):
            return
        self._next_round = now + ROUND_EVERY
        self._task = asyncio.create_task(self._guarded(who))

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _guarded(self, who: LeaseHolder) -> None:
        try:
            await self.refresh(who)
        except Exception as exc:  # прежнее подтверждение само истечёт в срок
            log.warning("%s: workspace check failed (%s)", who.principal, type(exc).__name__)

    async def refresh(self, who: LeaseHolder) -> dict[str, str]:
        """Проверяет проекты исполнителя, чьё подтверждение отозвано или скоро истечёт."""
        now, out = self._clock(), {}
        lasting = await self._access.verified(who.instance_id, who.epoch, now + RENEW_BEFORE)
        for project in sorted(executor_projects() - lasting):
            key = (who.instance_id, project)
            if key in self._retry_at and now < self._retry_at[key]:
                continue
            self._retry_at[key] = now + RETRY_AFTER
            out[project] = await self._prove(who, project)
            if out[project] == "ok":
                del self._retry_at[key]
            if self._said.get(project) != out[project]:
                self._said[project] = out[project]
                log.info("%s: workspace check of %s: %s", who.principal, project, out[project])
        return out

    async def _prove(self, who: LeaseHolder, project: str) -> str:
        async with get_session() as s:
            grant = await policy_repo.current_grant(s, ACCESS_ROOM, project)
            if who.principal not in policy_repo.principals_of(grant):
                return "not_granted"
            workspace_id = await repo.live_workspace_id(
                s, ACCESS_ROOM, project, who.principal, who.instance_id)
        if workspace_id is None:
            return "no_registered_workspace"
        probes = PgAccessProbes(ACCESS_ROOM)
        try:
            challenge = (await probes.issue(who.principal, who.instance, workspace_id, project,
                                            self._clock())).challenge
            seen = await self._broker.workspace_check(who.capability, project, challenge.nonce)
            problem = check_problem(challenge, seen)
            if problem is None:
                await probes.answer(who.principal, who.instance, ProbeAnswer(
                    challenge.nonce, challenge.binding, PROOF_TTL, seen.local_head,
                    seen.remote_head), self._clock())
                return "ok"
        except BrokerRefused as exc:
            problem = f"broker_{exc.code}"
            pause = max(RETRY_AFTER, timedelta(seconds=exc.retry_after_s or 0))
            self._retry_at[(who.instance_id, project)] = self._clock() + pause
            if exc.code in NOT_CHECKED:
                return problem
        except AttestationRejected as exc:
            problem = exc.reason
        async with get_session() as s:
            await repo.forget_project_result(s, ACCESS_ROOM, who.instance_id, project)
            await s.commit()
        return problem
