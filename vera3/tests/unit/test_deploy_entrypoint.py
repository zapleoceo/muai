"""Exercise the Vera release commit contract against temporary Git repositories."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[2] / "infra" / "deploy_entrypoint.sh"
DEPLOYED_REF = "refs/vera3/deployed"
DIRTY_PATH = ".git/vera3-deploy-dirty"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs Bash")


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def release_refs(tmp_path):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "master")
    _git(origin, "config", "user.email", "ci@example.test")
    _git(origin, "config", "user.name", "Test CI")
    _git(origin, "config", "core.autocrlf", "false")
    script = origin / "vera3" / "infra" / "deploy.sh"
    script.parent.mkdir(parents=True)
    script.write_text(
        'test "$VERA3_DEPLOY_LOCK_HELD" = 1 || exit 20\n'
        f'test -f {DIRTY_PATH} || exit 21\n'
        'printf "build-base: %s\\n" "$VERA3_BUILD_BASE"\n'
        'exit "${TEST_RELEASE_HEALTH:-0}"\n',
        encoding="utf-8", newline="\n",
    )
    _git(origin, "add", "--all")
    _git(origin, "commit", "-qm", "previous deployment")
    old = _git(origin, "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    _git(
        tmp_path, "clone", "-q", "-c", "core.autocrlf=false",
        str(origin), str(checkout),
    )
    _git(origin, "commit", "--allow-empty", "-qm", "tested release")
    verified = _git(origin, "rev-parse", "HEAD")
    _git(origin, "commit", "--allow-empty", "-qm", "newer master")
    _git(origin, "switch", "-qc", "unreviewed")
    _git(origin, "commit", "--allow-empty", "-qm", "outside master")
    other = _git(origin, "rev-parse", "HEAD")
    _git(checkout, "fetch", "-q", "origin", "unreviewed")
    _git(checkout, "update-ref", DEPLOYED_REF, old)
    return checkout, old, verified, other


def _deploy(checkout: Path, sha: str, health_status: int = 0):
    return subprocess.run(
        ["bash", "-c", 'source "$1"; deploy_checkout "$2"', "bash",
         ENTRYPOINT.as_posix(), sha],
        cwd=checkout, env={**os.environ, "TEST_RELEASE_HEALTH": str(health_status)},
        capture_output=True, text=True, timeout=30,
    )


def test_release_uses_tested_commit_when_master_has_advanced(release_refs):
    checkout, old, verified, _ = release_refs
    result = _deploy(checkout, verified)
    assert result.returncode == 0, result.stderr
    assert f"deployed-sha: {verified}" in result.stdout.splitlines()
    assert f"build-base: {old}" in result.stdout.splitlines()
    assert not (checkout / DIRTY_PATH).exists()
    assert _git(checkout, "rev-parse", "HEAD") == verified
    assert _git(checkout, "rev-parse", "origin/master") != verified
    assert _git(checkout, "rev-parse", DEPLOYED_REF) == verified


def test_release_refuses_older_or_outside_master(release_refs):
    checkout, old, verified, other = release_refs
    next_release = _deploy(checkout, verified)
    assert next_release.returncode == 0, next_release.stderr
    for target, expected_status in ((old, 14), (other, 13)):
        result = _deploy(checkout, target)
        assert result.returncode == expected_status, result.stderr
        assert "deployed-sha:" not in result.stdout
        assert _git(checkout, "rev-parse", "HEAD") == verified


@pytest.mark.parametrize("same_target", (False, True))
def test_failed_health_preserves_the_last_healthy_release_for_recovery(
    release_refs, same_target,
):
    checkout, old, verified, _ = release_refs
    target = old if same_target else verified
    result = _deploy(checkout, target, health_status=12)
    assert result.returncode == 12, result.stderr
    assert "deployed-sha:" not in result.stdout
    assert _git(checkout, "rev-parse", "HEAD") == target
    assert _git(checkout, "rev-parse", DEPLOYED_REF) == old
    assert (checkout / DIRTY_PATH).exists()

    recovered = _deploy(checkout, old)
    assert recovered.returncode == 0, recovered.stderr
    assert "build-base: " in recovered.stdout.splitlines()
    assert f"deployed-sha: {old}" in recovered.stdout.splitlines()
    assert _git(checkout, "rev-parse", DEPLOYED_REF) == old
    assert not (checkout / DIRTY_PATH).exists()


def test_old_entrypoint_checkout_mismatch_disables_selective_build(release_refs):
    checkout, old, verified, _ = release_refs
    _git(checkout, "fetch", "-q", "origin", "master")
    _git(checkout, "reset", "--hard", verified)
    assert _git(checkout, "rev-parse", DEPLOYED_REF) == old

    result = _deploy(checkout, verified)
    assert result.returncode == 0
    assert "build-base: " in result.stdout.splitlines()
    assert _git(checkout, "rev-parse", DEPLOYED_REF) == verified


def test_release_requires_the_bootstrapped_healthy_commit(release_refs):
    checkout, old, verified, _ = release_refs
    _git(checkout, "update-ref", "-d", DEPLOYED_REF)
    result = _deploy(checkout, verified)
    assert result.returncode == 19
    assert "git fetch" not in result.stdout
    assert _git(checkout, "rev-parse", "HEAD") == old


@pytest.mark.parametrize("command", ("", "a" * 39, "A" * 40, "a" * 40 + " "))
def test_forced_command_requires_a_full_lowercase_sha(command):
    result = subprocess.run(
        ["bash", ENTRYPOINT.as_posix()],
        env={**os.environ, "SSH_ORIGINAL_COMMAND": command},
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert "git fetch" not in result.stdout
