"""Контракт доверенной проверки доступа к проекту (ProjectAccess, Dot room #8826, #8829).

Ни проба живости, ни зеркало, ни ключ машины сами по себе checkout не доказывают. Доступ
подтверждает только доверенный управляемый рабочий процесс (WorkspaceVerifier): он
проверяет заранее заданный проект в своём рабочем каталоге и подписывает короткоживущий
результат. Сервер принимает его, лишь если совпадают все привязки AccessBinding (область
room + project, как у допусков), nonce выдан сервером и ещё не использован, время
результата не раньше выдачи nonce и в сроке, проверяющий доверен и его серверная область
покрывает room/project, а серверная правда о принципале, экземпляре и workspace та же.
Реализации проверяющего пока нет — в проде остаётся NoVerifiedAccess."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol, runtime_checkable

CHALLENGE_TTL = timedelta(seconds=60)
MAX_ATTESTATION_TTL = timedelta(hours=1)
MAX_PENDING = 1000

RejectReason = Literal["unknown_nonce", "binding_mismatch", "foreign_room", "bad_time",
                       "expired", "ttl_too_long", "untrusted_verifier", "out_of_scope",
                       "bad_signature", "stale_binding"]


class AttestationRejected(PermissionError):
    def __init__(self, reason: RejectReason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class AccessBinding:
    """Всё, к чему привязан результат; смена любого поля на сервере его отзывает."""
    room: str
    project_key: str
    repo: str
    principal: str
    workspace_id: str
    instance_id: str
    epoch: int
    grant_version: int


@dataclass(frozen=True)
class AccessChallenge:
    binding: AccessBinding
    nonce: str
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class AccessAttestation:
    binding: AccessBinding
    nonce: str
    verified_at: datetime
    expires_at: datetime
    verifier_id: str
    signature: str


def attestation_payload(att: AccessAttestation) -> bytes:
    """Канонические байты для подписи: всё, кроме самой подписи, в стабильном порядке."""
    body = {"binding": asdict(att.binding), "nonce": att.nonce,
            "verified_at": att.verified_at.isoformat(), "expires_at": att.expires_at.isoformat(),
            "verifier_id": att.verifier_id}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")


@runtime_checkable
class WorkspaceVerifier(Protocol):
    """Доверенный проверяющий: только он знает, как проверить подпись своего результата."""
    verifier_id: str

    def signature_valid(self, att: AccessAttestation) -> bool: ...


@runtime_checkable
class CurrentBindings(Protocol):
    """Серверная правда на момент проверки; None — нет, отозвано или неизвестно."""

    async def repo_of(self, room: str, project_key: str) -> str | None: ...

    async def grant_version(self, room: str, project_key: str) -> int | None: ...

    async def instance_owner(self, instance_id: str) -> tuple[str, int] | None:
        """(principal, текущая эпоха) экземпляра."""

    async def workspace_owner(self, workspace_id: str) -> tuple[str, str] | None:
        """(principal, instance_id), за которым сервер закрепил workspace; отозван — None."""

    async def verifier_scope(self, verifier_id: str) -> frozenset[tuple[str, str]] | None:
        """Пары (room, project_key), которые сервер доверяет проверяющему; отозван — None."""
