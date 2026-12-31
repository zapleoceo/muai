"""Freshly fetched parents define the PR tree; a moved head stops the run, a moved master does not."""

from __future__ import annotations

import runpy
import subprocess
from pathlib import Path

import pytest

checkout = runpy.run_path(str(Path(__file__).parents[2] / "scripts/ci_pr_checkout.py"))[
    "checkout"
]
BASE, TOPIC, OLD, TREE, MERGE = (character * 40 for character in "abcde")


class Git:
    def __init__(self, *, stale=False, moved=False, conflict=False, shallow=False):
        self.calls = []
        self.stale, self.moved, self.conflict, self.shallow = (
            stale,
            moved,
            conflict,
            shallow,
        )

    def __call__(self, *args):
        self.calls.append(args)
        if args == ("rev-parse", "--is-shallow-repository"):
            return str(self.shallow).lower()
        if args[0] in ("fetch", "checkout"):
            return ""
        if args[0] == "merge-tree":
            if self.conflict:
                raise subprocess.CalledProcessError(1, args)
            return TREE
        if args[0] == "commit-tree":
            return MERGE
        if args[0] == "cat-file":
            base = OLD if self.stale else BASE
            return f"tree {TREE}\nparent {base}\nparent {TOPIC}\n\nmerge"
        return {
            "refs/ci/master": BASE,
            "refs/ci/pr-head": OLD if self.moved else TOPIC,
            "HEAD": MERGE,
            "HEAD^{tree}": TREE,
        }[args[1]]


def test_exact_merge_keeps_checkout():
    git = Git()
    assert checkout("42", TOPIC, "", git) == (BASE, MERGE)
    assert not any(call[0] == "commit-tree" for call in git.calls)
    assert git.calls[1][-2:] == (
        "+refs/heads/master:refs/ci/master",
        "+refs/pull/42/head:refs/ci/pr-head",
    )


def test_stale_merge_rebuilt_on_fresh_master():
    git = Git(stale=True, shallow=True)
    assert checkout("42", TOPIC, BASE, git) == (BASE, MERGE)
    assert "--unshallow" in git.calls[1]
    assert (
        "commit-tree",
        TREE,
        "-p",
        BASE,
        "-p",
        TOPIC,
        "-m",
        "CI exact merge of freshly fetched master and PR head",
    ) in git.calls
    assert git.calls[-1] == ("checkout", "--detach", MERGE)


def test_moved_head_stops():
    git = Git(moved=True)
    with pytest.raises(ValueError, match=f"PR head moved from {TOPIC} to {OLD}"):
        checkout("42", TOPIC, "", git)
    assert not any(call[0] == "merge-tree" for call in git.calls)


def test_the_run_ends_on_the_base_it_started_with():
    git = Git()
    assert checkout("42", TOPIC, OLD, git) == (OLD, MERGE)
    assert ("merge-tree", "--write-tree", OLD, TOPIC) in git.calls


def test_conflict_stops_before_checkout():
    git = Git(conflict=True)
    with pytest.raises(subprocess.CalledProcessError):
        checkout("42", TOPIC, "", git)
    assert not any(call[0] == "checkout" for call in git.calls)


@pytest.mark.parametrize(
    ("number", "topic", "base"),
    [("../1", TOPIC, ""), ("1", "bad", ""), ("1", TOPIC, "bad")],
)
def test_invalid_identity_does_not_fetch(number, topic, base):
    git = Git()
    with pytest.raises(ValueError):
        checkout(number, topic, base, git)
    assert not git.calls


def test_all_pr_jobs_prepare_checkout_before_proof():
    import yaml

    workflow = yaml.safe_load(
        (Path(__file__).parents[3] / ".github/workflows/deploy.yml").read_text()
    )
    for name, job in workflow["jobs"].items():
        steps = job.get("steps", [])
        proof = [
            index
            for index, step in enumerate(steps)
            if step.get("uses") == "./.github/actions/qa-checkout-proof"
            or step.get("name") == "Record QA checkout"
        ]
        for index in proof:
            refresh = steps[index - 1]
            assert refresh["run"] == "python3 vera3/scripts/ci_pr_checkout.py"
            assert refresh["if"] == "github.event_name == 'pull_request'"
            if name != "docs":
                source = "image-plan" if name == "build" else "docs"
                assert (
                    refresh["env"]["CI_PINNED_BASE"]
                    == f"${{{{ needs.{source}.outputs.base }}}}"
                )
    assert (
        workflow["jobs"]["image-plan"]["outputs"]["base"]
        == "${{ needs.docs.outputs.base }}"
    )


def test_merge_commit_identity_is_fixed(monkeypatch):
    module = runpy.run_path(
        str(Path(__file__).parents[2] / "scripts/ci_pr_checkout.py")
    )
    calls = []

    def output(args, *, text, env):
        calls.append((args, text, env))
        return MERGE + "\n"

    monkeypatch.setattr(subprocess, "check_output", output)
    assert module["_git"]("commit-tree", TREE) == MERGE
    args, text, env = calls[0]
    assert args == ["git", "commit-tree", TREE] and text
    for role in ("AUTHOR", "COMMITTER"):
        assert env[f"GIT_{role}_NAME"] == "CI"
        assert env[f"GIT_{role}_EMAIL"] == "ci@localhost"
        assert env[f"GIT_{role}_DATE"] == "2000-01-01T00:00:00+00:00"
