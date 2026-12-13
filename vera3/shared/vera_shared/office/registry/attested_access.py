"""ProjectAccess поверх результатов доверенного проверяющего (контракт access_contract).

Сервер выдаёт одноразовый nonce под конкретную привязку (issue), принимает подписанный
результат (accept) и отдаёт снимку только проекты, чьи результаты действительны сейчас
(verified): не истекли, эпоха экземпляра текущая, версия допуска и репозиторий проекта
не менялись, рабочий каталог не отозван. Любое расхождение — проект выпадает (отзыв), а
не «был когда-то подтверждён». Хранение в памяти: это проект контракта на синтетической
заглушке, без прод-канарейки (room #8826); персистентность — вместе с реальным
проверяющим."""
from __future__ import annotations

import secrets
from datetime import datetime

from vera_shared.office.registry.access_contract import (
    CHALLENGE_TTL,
    MAX_ATTESTATION_TTL,
    AccessAttestation,
    AccessBinding,
    AccessChallenge,
    AttestationRejected,
    CurrentBindings,
    WorkspaceVerifier,
)


class AttestedAccess:
    def __init__(self, verifiers: list[WorkspaceVerifier], current: CurrentBindings) -> None:
        self._verifiers = {v.verifier_id: v for v in verifiers}
        self._current = current
        self._pending: dict[str, AccessChallenge] = {}
        self._accepted: dict[tuple[str, str], AccessAttestation] = {}

    def issue(self, binding: AccessBinding, now: datetime) -> AccessChallenge:
        challenge = AccessChallenge(binding, secrets.token_urlsafe(24), now + CHALLENGE_TTL)
        self._pending[challenge.nonce] = challenge
        return challenge

    async def _still_bound(self, binding: AccessBinding) -> bool:
        cur = self._current
        return (await cur.repo_of(binding.project_key) == binding.repo
                and await cur.grant_version(binding.project_key) == binding.grant_version
                and await cur.instance_epoch(binding.instance_id) == binding.epoch
                and not await cur.workspace_revoked(binding.workspace_id))

    async def accept(self, att: AccessAttestation, now: datetime) -> None:
        """Nonce расходуется при первой попытке — и удачной, и нет: повтор не пройдёт."""
        challenge = self._pending.pop(att.nonce, None)
        if challenge is None or challenge.expires_at <= now:
            raise AttestationRejected("unknown_nonce")
        if att.binding != challenge.binding:
            raise AttestationRejected("binding_mismatch")
        if att.expires_at <= now or att.verified_at > now:
            raise AttestationRejected("expired")
        if att.expires_at - att.verified_at > MAX_ATTESTATION_TTL:
            raise AttestationRejected("ttl_too_long")
        verifier = self._verifiers.get(att.verifier_id)
        if verifier is None:
            raise AttestationRejected("untrusted_verifier")
        if not verifier.signature_valid(att):
            raise AttestationRejected("bad_signature")
        if not await self._still_bound(att.binding):
            raise AttestationRejected("stale_binding")
        self._accepted[(att.binding.instance_id, att.binding.project_key)] = att

    async def verified(self, executor_id: str, epoch: int, now: datetime) -> frozenset[str]:
        projects: set[str] = set()
        for (instance_id, project_key), att in list(self._accepted.items()):
            if instance_id != executor_id:
                continue
            if (att.binding.epoch != epoch or att.expires_at <= now
                    or not await self._still_bound(att.binding)):
                del self._accepted[(instance_id, project_key)]
                continue
            projects.add(project_key)
        return frozenset(projects)
