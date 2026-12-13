"""Пробы доступа к проекту, на которые отвечает сам исполнитель (контракт #154, Dot #8939).

Сервер выдаёт одноразовую пробу (nonce, TTL 60 с) под привязку AccessBinding конкретного
экземпляра: workspace, проект, репозиторий и путь — из записи владельца, экземпляр и
эпоха — из проверенного handle, версия допуска — текущая. Отвечает только тот же
экземпляр (токен + handle) после локальных проверок в своём workspace своими учётными
данными; ключей и секретов нет. Проба расходуется первой попыткой под FOR UPDATE
отдельным коммитом до проверок, просроченная тоже: ответ после TTL получает expired,
повтор того же nonce — unknown_nonce. Причины отказа — RejectReason контракта; bad_signature
здесь не возникает: подпись заменена аутентифицированным экземпляром."""
from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from vera_shared.db.engine import get_session
from vera_shared.db.models_office_access import OfficeAccessProbeRow
from vera_shared.office.dispatch.route_adapter import as_utc
from vera_shared.office.registry import access_repo as repo
from vera_shared.office.registry.access_contract import (
    CHALLENGE_TTL,
    MAX_PENDING,
    AccessAttestation,
    AccessBinding,
    AccessChallenge,
    AttestationRejected,
)
from vera_shared.office.registry.access_truth import binding_holds, workspace_covers
from vera_shared.office.registry.attested_access import check_attestation_shape
from vera_shared.office.registry.refusals import HelloRequired
from vera_shared.office.registry.rows import naive_at
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.room.lease_instances import resolve_instance


@dataclass(frozen=True)
class IssuedProbe:
    challenge: AccessChallenge
    path: str


@dataclass(frozen=True)
class ProbeAnswer:
    nonce: str
    binding: AccessBinding
    ttl: timedelta
    head: str | None = None
    remote_head: str | None = None


def nonce_digest(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


def _aware(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise ValueError("an aware UTC clock is required")
    return now


def binding_of(row: Any) -> AccessBinding:
    return AccessBinding(row.room, row.project_key, row.repo, row.principal, row.workspace_id,
                         row.instance_id, row.epoch, row.grant_version)


class PgAccessProbes:
    def __init__(self, room: str) -> None:
        self._room = room

    async def issue(self, principal: str, handle: str, workspace_id: str, project: str,
                    now: datetime) -> IssuedProbe:
        at, key = naive_at(_aware(now)), project_key_or_none(project)
        async with get_session() as s:
            ident = await resolve_instance(s, principal, handle)
            if ident is None:
                raise ValueError("an access probe needs the instance handle")
            executor = await repo.current_executor(s, ident.instance_id)
            if executor is None:
                raise HelloRequired
            ws = await repo.workspace(s, workspace_id)
            if (ws is None or key is None or ws.revoked_at is not None
                    or (ws.room, ws.project_key, ws.principal, ws.machine)
                    != (self._room, key, principal, executor.machine)):
                raise AttestationRejected("out_of_scope")
            version = await repo.grant_version(s, self._room, key)
            if version is None:
                raise AttestationRejected("stale_binding")
            await repo.sweep_probes(s, at, MAX_PENDING - 1)
            binding = AccessBinding(self._room, key, ws.repo, principal, workspace_id,
                                    ident.instance_id, ident.epoch, version)
            challenge = AccessChallenge(binding, secrets.token_urlsafe(24), now,
                                        now + CHALLENGE_TTL)
            s.add(OfficeAccessProbeRow(
                nonce_sha256=nonce_digest(challenge.nonce), issued_at=at,
                expires_at=naive_at(challenge.expires_at), **binding.__dict__))
            path = ws.path
            await s.commit()
        return IssuedProbe(challenge, path)

    async def answer(self, principal: str, handle: str, answer: ProbeAnswer,
                     now: datetime) -> AccessAttestation:
        at = naive_at(_aware(now))
        async with get_session() as s:
            row = await repo.probe_for_update(s, nonce_digest(answer.nonce))
            if row is None or row.used_at is not None:
                raise AttestationRejected("unknown_nonce")
            issued_at, expires_at = as_utc(row.issued_at), as_utc(row.expires_at)
            row.used_at, bound = at, binding_of(row)
            await s.commit()
            if issued_at is None or expires_at is None:
                raise AttestationRejected("unknown_nonce")
            if expires_at <= now:
                raise AttestationRejected("expired")
            att = AccessAttestation(answer.binding, answer.nonce, now, now + answer.ttl,
                                    bound.instance_id, "")
            check_attestation_shape(self._room, att,
                                    AccessChallenge(bound, answer.nonce, issued_at, expires_at),
                                    now)
            ident = await resolve_instance(s, principal, handle)
            if ident is None or (principal, ident.instance_id, ident.epoch) != (
                    bound.principal, bound.instance_id, bound.epoch):
                raise AttestationRejected("untrusted_verifier")
            if not workspace_covers(await repo.workspace(s, bound.workspace_id), bound):
                raise AttestationRejected("out_of_scope")
            if not await binding_holds(s, bound):
                raise AttestationRejected("stale_binding")
            await repo.upsert_result(s, {
                **bound.__dict__, "nonce_sha256": nonce_digest(answer.nonce),
                "verified_at": at, "expires_at": naive_at(att.expires_at), "accepted_at": at,
                "evidence": {"head": answer.head, "remote_head": answer.remote_head}})
            await s.commit()
        return att
