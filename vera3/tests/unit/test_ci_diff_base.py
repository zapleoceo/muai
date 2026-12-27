"""Exercise the GitHub merge ref and deployment diff against real Git history."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    repo = tmp_path_factory.mktemp("ci-history")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "CI test")
    git("config", "user.email", "ci@example.invalid")
    git("config", "commit.gpgsign", "false")
    scripts = repo / "vera3/scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(SCRIPTS / "ci_docker_services.py", scripts / "ci_docker_services.py")
    services = repo / "vera3/services"
    for name in ("dashboard", "dispatcher", "gateway"):
        (services / name).mkdir(parents=True)
        (services / name / "Dockerfile").touch()
    git("add", ".")
    git("commit", "-qm", "initial")
    old = git("rev-parse", "HEAD")
    git("checkout", "-qb", "topic")
    (services / "dashboard/app.py").touch()
    git("add", ".")
    git("commit", "-qm", "PR")
    topic = git("rev-parse", "HEAD")
    git("checkout", "-q", "main")
    (services / "gateway/app.py").touch()
    git("add", ".")
    git("commit", "-qm", "unrelated base update")
    base = git("rev-parse", "HEAD")
    git("merge", "-q", "--no-ff", "-m", "synthetic merge", topic)
    return repo, old, topic, base, git("rev-parse", "HEAD")


def _diff_base(repo, head, base, topic, **overrides):
    env = dict(os.environ, CI_HEAD=head, CI_PR_BASE=base, CI_PR_HEAD=topic,
               CI_EVENT="pull_request", GITHUB_REF="refs/pull/123/merge", CI_BEFORE="",
               CI_PREMERGE="false", GITHUB_BASE_REF="master")
    env.update(overrides)
    return subprocess.check_output(
        ["bash", (SCRIPTS / "ci_diff_base.sh").as_posix()], cwd=repo, env=env, text=True,
        stderr=subprocess.PIPE,
    ).strip()


@pytest.mark.parametrize("stale", [True, False])
def test_pr_uses_actual_target_without_unrelated_gateway_build(history, stale):
    repo, old, topic, base, merge = history
    actual = _diff_base(repo, merge, old if stale else base, topic)
    assert actual == base
    plan = subprocess.check_output(
        [sys.executable, "vera3/scripts/ci_docker_services.py", actual, merge], cwd=repo,
    )
    assert json.loads(plan) == ["dashboard", "dispatcher"]


def test_only_a_verified_pr_merge_can_override_event_base(history):
    repo, old, topic, base, merge = history
    assert _diff_base(repo, merge, old, base) == old
    assert _diff_base(repo, merge, old, "") == old
    assert _diff_base(repo, merge, old, topic, GITHUB_REF="refs/heads/main") == old
    assert _diff_base(repo, topic, base, topic) == base


def test_premerge_requires_the_current_master(history, tmp_path):
    repo, old, topic, base, merge = history
    upstream = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(upstream)], check=True)
    subprocess.run(["git", "remote", "add", "origin", upstream.as_posix()], cwd=repo, check=True)
    subprocess.run(["git", "push", "-q", "origin", f"{base}:refs/heads/master"], cwd=repo, check=True)

    assert _diff_base(repo, merge, old, topic, CI_PREMERGE="true") == base
    with pytest.raises(subprocess.CalledProcessError) as unverified:
        _diff_base(repo, topic, base, topic, CI_PREMERGE="true")
    assert "requires a verified PR merge ref" in unverified.value.stderr

    subprocess.run(["git", "push", "-q", "origin", f"{merge}:refs/heads/master"], cwd=repo, check=True)
    with pytest.raises(subprocess.CalledProcessError) as stale:
        _diff_base(repo, merge, old, topic, CI_PREMERGE="true")
    assert f"current master is {merge}" in stale.value.stderr
    assert _diff_base(repo, merge, old, topic) == base


def test_push_keeps_before_across_multiple_commits(history):
    repo, old, topic, base, merge = history
    assert _diff_base(repo, merge, base, topic, CI_EVENT="push", CI_BEFORE=old) == old
    assert _diff_base(repo, base, topic, "", CI_EVENT="push", CI_BEFORE="0" * 40) == old
    assert _diff_base(repo, old, topic, "", CI_EVENT="push", CI_BEFORE="0" * 40) == old
    with pytest.raises(subprocess.CalledProcessError):
        _diff_base(repo, "f" * 40, topic, "", CI_EVENT="push", CI_BEFORE="0" * 40)
