"""ProjectAccess поверх результатов доверенного проверяющего (контракт access_contract).

Экземпляр обслуживает одну комнату: допуски (#151) имеют область room + project, и
результат чужой комнаты не принимается. Сервер выдаёт одноразовый nonce под конкретную
привязку (issue), принимает подписанный результат (accept) и отдаёт снимку только проекты,
чьи результаты действительны сейчас (verified). Любое расхождение с серверной правдой —
смена эпохи, владельца экземпляра или workspace, версии допуска, репозитория, отзыв или
сужение области проверяющего, истечение — удаляет результат. Ожидающие nonce и принятые
результаты ограничены и чистятся. Хранение в памяти: проект контракта на синтетической
заглушке, без прод-канарейки (room #8826, #8829)."""
from __future__ import annotations

import secrets
from datetime import datetime

from vera_shared.office.registry.access_contract import (
    CHALLENGE_TTL,
    MAX_ATTESTATION_TTL,
    MAX_PENDING,
    AccessAttestation,
    AccessBinding,
    AccessChallenge,
    AttestationRejected,
    CurrentBindings,
    WorkspaceVerifier,
)


def _aware(at: datetime) -> bool:
    return at.utcoffset() is not None


def check_attestation_shape(room: str, att: AccessAttestation, challenge: AccessChallenge,
                            now: datetime) -> None:
    """Проверки формы результата против выданного nonce; общие для памяти и Postgres."""
    if att.binding.room != room:
        raise AttestationRejected("foreign_room")
    if att.binding != challenge.binding:
        raise AttestationRejected("binding_mismatch")
    if not (_aware(att.verified_at) and _aware(att.expires_at)) or (
            att.verified_at < challenge.issued_at or att.verified_at > now):
        raise AttestationRejected("bad_time")
    if att.expires_at <= now:
        raise AttestationRejected("expired")
    if att.expires_at - att.verified_at > MAX_ATTESTATION_TTL:
        raise AttestationRejected("ttl_too_long")


class AttestedAccess:
    def __init__(self, room: str, verifiers: list[WorkspaceVerifier],
                 current: CurrentBindings) -> None:
        self._room, self._current = room, current
        self._verifiers = {v.verifier_id: v for v in verifiers}
        self._pending: dict[str, AccessChallenge] = {}
        self._accepted: dict[tuple[str, str], AccessAttestation] = {}

    def _sweep(self, now: datetime) -> None:
        for nonce in [n for n, c in self._pending.items() if c.expires_at <= now]:
            del self._pending[nonce]
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]

    def issue(self, binding: AccessBinding, now: datetime) -> AccessChallenge:
        if not _aware(now):
            raise ValueError("an aware UTC clock is required")
        if binding.room != self._room:
            raise AttestationRejected("foreign_room")
        self._sweep(now)
        challenge = AccessChallenge(binding, secrets.token_urlsafe(24), now, now + CHALLENGE_TTL)
        self._pending[challenge.nonce] = challenge
        return challenge

    async def _still_bound(self, att: AccessAttestation) -> bool:
        b, cur = att.binding, self._current
        scope = await cur.verifier_scope(att.verifier_id)
        return (scope is not None and (b.room, b.project_key) in scope
                and await cur.repo_of(b.room, b.project_key) == b.repo
                and await cur.grant_version(b.room, b.project_key) == b.grant_version
                and await cur.instance_owner(b.instance_id) == (b.principal, b.epoch)
                and await cur.workspace_owner(b.workspace_id) == (b.principal, b.instance_id))

    async def accept(self, att: AccessAttestation, now: datetime) -> None:
        """Nonce расходуется при первой попытке — и удачной, и нет: повтор не пройдёт."""
        challenge = self._pending.pop(att.nonce, None)
        if challenge is None or challenge.expires_at <= now:
            raise AttestationRejected("unknown_nonce")
        check_attestation_shape(self._room, att, challenge, now)
        verifier = self._verifiers.get(att.verifier_id)
        if verifier is None:
            raise AttestationRejected("untrusted_verifier")
        scope = await self._current.verifier_scope(att.verifier_id)
        if scope is None or (att.binding.room, att.binding.project_key) not in scope:
            raise AttestationRejected("out_of_scope")
        if not verifier.signature_valid(att):
            raise AttestationRejected("bad_signature")
        if not await self._still_bound(att):
            raise AttestationRejected("stale_binding")
        self._accepted[(att.binding.instance_id, att.binding.project_key)] = att

    async def verified(self, executor_id: str, epoch: int, now: datetime, *,
                       session: object = None) -> frozenset[str]:
        del session  # синтетика в памяти, без транзакции
        projects: set[str] = set()
        for key, att in list(self._accepted.items()):
            if att.expires_at <= now or not await self._still_bound(att):
                del self._accepted[key]
            elif key[0] == executor_id and att.binding.epoch == epoch:
                projects.add(key[1])
        return frozenset(projects)
