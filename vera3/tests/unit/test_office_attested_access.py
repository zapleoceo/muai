"""Контракт доверенной проверки доступа к проекту на синтетической заглушке (room #8826).

Результат принимается только под выданный сервером одноразовый nonce, при совпадении всех
привязок, в срок и с подписью доверенного проверяющего; смена любой привязки его отзывает."""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from vera_shared.office.registry.access_contract import (
    AccessAttestation,
    AccessBinding,
    AttestationRejected,
    CurrentBindings,
    WorkspaceVerifier,
    attestation_payload,
)
from vera_shared.office.registry.attested_access import AttestedAccess
from vera_shared.office.registry.directory import ProjectAccess

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)
BINDING = AccessBinding("vera", "zapleoceo/muai", "claude", "ws-acer-1", "li_a", 3, 2)


class SyntheticVerifier:
    """Только для тестов: подпись HMAC тестовым ключом, не прод-проверяющий."""

    def __init__(self, verifier_id: str = "synthetic", key: bytes = b"test-only-key") -> None:
        self.verifier_id, self._key = verifier_id, key

    def sign(self, att: AccessAttestation) -> AccessAttestation:
        sig = hmac.new(self._key, attestation_payload(att), hashlib.sha256).hexdigest()
        return replace(att, signature=sig)

    def signature_valid(self, att: AccessAttestation) -> bool:
        return hmac.compare_digest(self.sign(att).signature, att.signature)


class Current:
    def __init__(self) -> None:
        self.repos = {"vera": "zapleoceo/muai"}
        self.grants = {"vera": 2}
        self.epochs = {"li_a": 3}
        self.revoked: set[str] = set()

    async def repo_of(self, project_key):
        return self.repos.get(project_key)

    async def grant_version(self, project_key):
        return self.grants.get(project_key)

    async def instance_epoch(self, instance_id):
        return self.epochs.get(instance_id)

    async def workspace_revoked(self, workspace_id):
        return workspace_id in self.revoked


def _signed(verifier: SyntheticVerifier, nonce: str, *, binding: AccessBinding = BINDING,
            ttl: timedelta = timedelta(minutes=10), verified_at: datetime = NOW,
            ) -> AccessAttestation:
    return verifier.sign(AccessAttestation(binding, nonce, verified_at, verified_at + ttl,
                                           verifier.verifier_id, ""))


def _access() -> tuple[AttestedAccess, SyntheticVerifier, Current]:
    verifier, current = SyntheticVerifier(), Current()
    return AttestedAccess([verifier], current), verifier, current


async def test_contract_shapes() -> None:
    access, verifier, current = _access()
    assert isinstance(access, ProjectAccess)
    assert isinstance(verifier, WorkspaceVerifier) and isinstance(current, CurrentBindings)


async def test_a_signed_result_for_the_issued_nonce_verifies_the_project() -> None:
    access, verifier, _ = _access()
    challenge = access.issue(BINDING, NOW)
    await access.accept(_signed(verifier, challenge.nonce), NOW)
    assert await access.verified("li_a", 3, NOW) == {"vera"}
    assert await access.verified("li_b", 3, NOW) == frozenset()


async def test_a_nonce_is_single_use_even_after_a_failed_attempt() -> None:
    access, verifier, _ = _access()
    challenge = access.issue(BINDING, NOW)
    good = _signed(verifier, challenge.nonce)
    with pytest.raises(AttestationRejected) as bad:
        await access.accept(replace(good, signature="0" * 64), NOW)
    assert bad.value.reason == "bad_signature"
    with pytest.raises(AttestationRejected) as replayed:
        await access.accept(good, NOW)
    assert replayed.value.reason == "unknown_nonce"
    late = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match="unknown_nonce"):
        await access.accept(_signed(verifier, late.nonce), NOW + timedelta(minutes=2))


@pytest.mark.parametrize("field", ["project_key", "repo", "principal", "workspace_id",
                                   "instance_id", "epoch", "grant_version"])
async def test_every_binding_field_must_match_the_challenge(field) -> None:
    access, verifier, _ = _access()
    challenge = access.issue(BINDING, NOW)
    other = replace(BINDING, **{field: 99 if isinstance(getattr(BINDING, field), int)
                                else "other"})
    with pytest.raises(AttestationRejected) as exc:
        await access.accept(_signed(verifier, challenge.nonce, binding=other), NOW)
    assert exc.value.reason == "binding_mismatch"


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"ttl": timedelta(hours=2)}, "ttl_too_long"),
    ({"verified_at": NOW - timedelta(hours=1), "ttl": timedelta(minutes=30)}, "expired"),
    ({"verified_at": NOW + timedelta(minutes=5)}, "expired"),
])
async def test_lifetime_is_short_and_current(kwargs, reason) -> None:
    access, verifier, _ = _access()
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected) as exc:
        await access.accept(_signed(verifier, challenge.nonce, **kwargs), NOW)
    assert exc.value.reason == reason


async def test_only_a_trusted_verifier_counts() -> None:
    access, _, _ = _access()
    stranger = SyntheticVerifier("stranger", b"other-key")
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match="untrusted_verifier"):
        await access.accept(_signed(stranger, challenge.nonce), NOW)


async def test_server_truth_must_match_at_acceptance() -> None:
    access, verifier, current = _access()
    current.grants["vera"] = 3
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match="stale_binding"):
        await access.accept(_signed(verifier, challenge.nonce), NOW)


@pytest.mark.parametrize("change", ["grant", "repo", "epoch", "revoke", "expire", "asked_epoch"])
async def test_any_binding_change_revokes_the_result(change) -> None:
    access, verifier, current = _access()
    challenge = access.issue(BINDING, NOW)
    await access.accept(_signed(verifier, challenge.nonce), NOW)
    at, epoch = NOW, 3
    if change == "grant":
        current.grants["vera"] = 3
    elif change == "repo":
        current.repos["vera"] = "zapleoceo/other"
    elif change == "epoch":
        current.epochs["li_a"] = 4
    elif change == "revoke":
        current.revoked.add("ws-acer-1")
    elif change == "expire":
        at = NOW + timedelta(minutes=11)
    else:
        epoch = 4
    assert await access.verified("li_a", epoch, at) == frozenset()
    current.__init__()
    assert await access.verified("li_a", 3, NOW) == frozenset()
