"""Контракт доверенной проверки доступа к проекту на синтетической заглушке (room #8826,
#8829). Результат принимается только в своей комнате, под выданный сервером одноразовый
nonce, при совпадении всех привязок с серверной правдой, во времени после выдачи nonce,
от доверенного проверяющего в его области; смена любой привязки его отзывает."""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from vera_shared.office.ports.executor_directory import ProjectAccess
from vera_shared.office.registry import access_contract
from vera_shared.office.registry.access_contract import (
    AccessAttestation,
    AccessBinding,
    AttestationRejected,
    CurrentBindings,
    WorkspaceVerifier,
    attestation_payload,
)
from vera_shared.office.registry.attested_access import AttestedAccess

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)
BINDING = AccessBinding("main", "vera", "zapleoceo/muai", "claude", "ws-acer-1", "li_a", 3, 2)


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
        self.repos = {("main", "vera"): "zapleoceo/muai", ("other", "vera"): "zapleoceo/muai"}
        self.grants = {("main", "vera"): 2, ("other", "vera"): 2}
        self.instances = {"li_a": ("claude", 3)}
        self.workspaces = {"ws-acer-1": ("claude", "li_a")}
        self.scopes = {"synthetic": frozenset({("main", "vera")}),
                       "stranger": frozenset({("main", "vera")})}

    async def repo_of(self, room, project_key):
        return self.repos.get((room, project_key))

    async def grant_version(self, room, project_key):
        return self.grants.get((room, project_key))

    async def instance_owner(self, instance_id):
        return self.instances.get(instance_id)

    async def workspace_owner(self, workspace_id):
        return self.workspaces.get(workspace_id)

    async def verifier_scope(self, verifier_id):
        return self.scopes.get(verifier_id)


def _signed(verifier: SyntheticVerifier, nonce: str, *, binding: AccessBinding = BINDING,
            ttl: timedelta = timedelta(minutes=10), verified_at: datetime = NOW,
            ) -> AccessAttestation:
    return verifier.sign(AccessAttestation(binding, nonce, verified_at, verified_at + ttl,
                                           verifier.verifier_id, ""))


def _access(room: str = "main") -> tuple[AttestedAccess, SyntheticVerifier, Current]:
    verifier, current = SyntheticVerifier(), Current()
    return AttestedAccess(room, [verifier], current), verifier, current


async def _accepted() -> tuple[AttestedAccess, Current]:
    access, verifier, current = _access()
    challenge = access.issue(BINDING, NOW)
    await access.accept(_signed(verifier, challenge.nonce), NOW)
    return access, current


async def test_contract_shapes() -> None:
    access, verifier, current = _access()
    assert isinstance(access, ProjectAccess)
    assert isinstance(verifier, WorkspaceVerifier) and isinstance(current, CurrentBindings)


async def test_a_signed_result_for_the_issued_nonce_verifies_the_project() -> None:
    access, _ = await _accepted()
    assert await access.verified("li_a", 3, NOW) == {"vera"}
    assert await access.verified("li_b", 3, NOW) == frozenset()
    assert await access.verified("li_a", 4, NOW) == frozenset()


async def test_a_foreign_room_is_refused_at_issue_and_accept() -> None:
    access, verifier, _ = _access()
    foreign = replace(BINDING, room="other")
    with pytest.raises(AttestationRejected, match="foreign_room"):
        access.issue(foreign, NOW)
    other_room, _, _ = _access("other")
    challenge = other_room.issue(foreign, NOW)
    access._pending[challenge.nonce] = challenge
    with pytest.raises(AttestationRejected, match="foreign_room"):
        await access.accept(_signed(verifier, challenge.nonce, binding=foreign), NOW)


async def test_a_nonce_is_single_use_even_after_a_failed_attempt() -> None:
    access, verifier, _ = _access()
    challenge = access.issue(BINDING, NOW)
    good = _signed(verifier, challenge.nonce)
    with pytest.raises(AttestationRejected, match="bad_signature"):
        await access.accept(replace(good, signature="0" * 64), NOW)
    with pytest.raises(AttestationRejected, match="unknown_nonce"):
        await access.accept(good, NOW)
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
    with pytest.raises(AttestationRejected, match="binding_mismatch"):
        await access.accept(_signed(verifier, challenge.nonce, binding=other), NOW)


@pytest.mark.parametrize(("kwargs", "reason"), [
    ({"ttl": timedelta(hours=2)}, "ttl_too_long"),
    ({"verified_at": NOW - timedelta(seconds=1)}, "bad_time"),
    ({"verified_at": NOW + timedelta(minutes=5)}, "bad_time"),
    ({"verified_at": NOW.replace(tzinfo=None)}, "bad_time"),
])
async def test_attestation_time_is_aware_after_issue_and_short(kwargs, reason) -> None:
    access, verifier, _ = _access()
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match=reason):
        await access.accept(_signed(verifier, challenge.nonce, **kwargs), NOW)


async def test_only_a_trusted_verifier_in_its_scope_counts() -> None:
    access, verifier, current = _access()
    stranger = SyntheticVerifier("stranger", b"other-key")
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match="untrusted_verifier"):
        await access.accept(_signed(stranger, challenge.nonce), NOW)
    current.scopes["synthetic"] = frozenset({("main", "sim")})
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match="out_of_scope"):
        await access.accept(_signed(verifier, challenge.nonce), NOW)


@pytest.mark.parametrize("truth", ["grant", "instance_owner", "workspace_owner"])
async def test_server_truth_must_match_at_acceptance(truth) -> None:
    access, verifier, current = _access()
    if truth == "grant":
        current.grants[("main", "vera")] = 3
    elif truth == "instance_owner":
        current.instances["li_a"] = ("codex", 3)
    else:
        current.workspaces["ws-acer-1"] = ("claude", "li_other")
    challenge = access.issue(BINDING, NOW)
    with pytest.raises(AttestationRejected, match="stale_binding"):
        await access.accept(_signed(verifier, challenge.nonce), NOW)


@pytest.mark.parametrize("change", ["grant", "repo", "epoch", "instance_principal",
                                    "workspace_rebound", "workspace_revoked",
                                    "verifier_revoked", "verifier_scope_narrowed", "expire"])
async def test_any_binding_change_revokes_the_result(change) -> None:
    access, current = await _accepted()
    at = NOW
    if change == "grant":
        current.grants[("main", "vera")] = 3
    elif change == "repo":
        current.repos[("main", "vera")] = "zapleoceo/other"
    elif change == "epoch":
        current.instances["li_a"] = ("claude", 4)
    elif change == "instance_principal":
        current.instances["li_a"] = ("codex", 3)
    elif change == "workspace_rebound":
        current.workspaces["ws-acer-1"] = ("claude", "li_b")
    elif change == "workspace_revoked":
        del current.workspaces["ws-acer-1"]
    elif change == "verifier_revoked":
        del current.scopes["synthetic"]
    elif change == "verifier_scope_narrowed":
        current.scopes["synthetic"] = frozenset({("other", "vera")})
    else:
        at = NOW + timedelta(minutes=11)
    assert await access.verified("li_a", 3, at) == frozenset()
    current.__init__()
    assert await access.verified("li_a", 3, NOW) == frozenset()


async def test_pending_nonces_are_swept_and_capped(monkeypatch) -> None:
    access, _, _ = _access()
    old = access.issue(BINDING, NOW)
    access.issue(BINDING, NOW + timedelta(minutes=2))
    assert old.nonce not in access._pending
    monkeypatch.setattr(access_contract, "MAX_PENDING", 3)
    monkeypatch.setattr("vera_shared.office.registry.attested_access.MAX_PENDING", 3)
    for _ in range(5):
        access.issue(BINDING, NOW + timedelta(minutes=2))
    assert len(access._pending) <= 3
