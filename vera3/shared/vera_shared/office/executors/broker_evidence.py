"""Шов доказательства доступа к проекту для варианта D (Dot room #8903).

Проверяющий здесь — рабочий каталог, которым управляет брокер: событие прогона
`workspace.ready` (project_key, head_sha, branch) говорит, что каталог проекта есть и
обновлён из репозитория по серверному удостоверению брокера. Само по себе это не
доказательство: событие не подписано и не привязано к nonce сервера. Поэтому здесь
только шов: `WorkspaceEvidence` и его перевод в `AccessBinding` контракта
(access_contract.py). Принимает и подписывает результат PG-проверяющий из
параллельного PR (office-v2-workspace-verifier) — он реализует `WorkspaceEvidenceSink`.
В проде — `DiscardEvidence` и `NoVerifiedAccess`."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from vera_shared.office.executors.broker_port import BrokerEvent
from vera_shared.office.registry.access_contract import AccessBinding


@dataclass(frozen=True)
class WorkspaceEvidence:
    principal: str
    instance_id: str
    epoch: int
    capability: str
    project_key: str
    workspace_id: str
    head_sha: str
    branch: str | None
    broker_run_id: int
    observed_at: datetime


def workspace_id_of(capability: str, project_key: str) -> str:
    """Имя в форме WORKSPACE_RE; его же владелец берёт для записи access_workspaces_cli."""
    return f"aibroker-{capability.removeprefix('agent:')}-{project_key}"


def evidence_from(event: BrokerEvent, *, principal: str, instance_id: str, epoch: int,
                  capability: str, run_id: int, now: datetime) -> WorkspaceEvidence | None:
    if event.type != "workspace.ready":
        return None
    project, sha = event.payload.get("project_key"), event.payload.get("head_sha")
    if not isinstance(project, str) or not isinstance(sha, str) or not project or not sha:
        return None
    branch = event.payload.get("branch")
    return WorkspaceEvidence(principal, instance_id, epoch, capability, project,
                             workspace_id_of(capability, project), sha,
                             branch if isinstance(branch, str) else None, run_id, now)


def binding_for(ev: WorkspaceEvidence, *, room: str, repo: str,
                grant_version: int) -> AccessBinding:
    """Привязка, под которую проверяющий выдаёт nonce и подписывает результат."""
    return AccessBinding(room=room, project_key=ev.project_key, repo=repo,
                         principal=ev.principal, workspace_id=ev.workspace_id,
                         instance_id=ev.instance_id, epoch=ev.epoch,
                         grant_version=grant_version)


@runtime_checkable
class WorkspaceEvidenceSink(Protocol):
    async def observed(self, evidence: WorkspaceEvidence) -> None: ...


class DiscardEvidence:
    """Прод до проверяющего: свидетельство не становится доступом."""

    async def observed(self, evidence: WorkspaceEvidence) -> None:
        return None
