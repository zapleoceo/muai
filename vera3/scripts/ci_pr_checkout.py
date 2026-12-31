"""Pin every PR job to a freshly fetched master/head merge before running gates."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

Git = Callable[..., str]
_SHA = re.compile(r"[0-9a-f]{40}")


def checkout(number: str, topic: str, expected_base: str, git: Git) -> tuple[str, str]:
    if not re.fullmatch(r"[1-9][0-9]*", number) or not _SHA.fullmatch(topic):
        raise ValueError("Invalid PR identity")
    if expected_base and not _SHA.fullmatch(expected_base):
        raise ValueError("Invalid pinned base")
    options = (
        ["--unshallow"] if git("rev-parse", "--is-shallow-repository") == "true" else []
    )
    git(
        "fetch",
        "--no-tags",
        *options,
        "origin",
        "+refs/heads/master:refs/ci/master",
        f"+refs/pull/{number}/head:refs/ci/pr-head",
    )
    base = git("rev-parse", "refs/ci/master")
    fetched = git("rev-parse", "refs/ci/pr-head")
    if not _SHA.fullmatch(base) or not _SHA.fullmatch(fetched):
        raise ValueError("Invalid fetched PR or master SHA")
    if fetched != topic:
        raise ValueError(f"PR head moved from {topic} to {fetched}; start a fresh run")
    if expected_base and base != expected_base:
        raise ValueError(f"master moved from {expected_base} to {base}; start a fresh run")
    tree = git("merge-tree", "--write-tree", base, topic)
    if not _SHA.fullmatch(tree):
        raise ValueError("Merge did not produce one exact tree")
    current = git("rev-parse", "HEAD")
    header = git("cat-file", "commit", "HEAD").split("\n\n", 1)[0]
    parents = [
        line.split()[1] for line in header.splitlines() if line.startswith("parent ")
    ]
    if parents != [base, topic] or git("rev-parse", "HEAD^{tree}") != tree:
        current = git(
            "commit-tree",
            tree,
            "-p",
            base,
            "-p",
            topic,
            "-m",
            "CI exact merge of freshly fetched master and PR head",
        )
        git("checkout", "--detach", current)
    return base, current


def _git(*args: str) -> str:
    # Identical parent/tree inputs must yield the same checkout in every matrix job.
    identity = {
        f"GIT_{role}_{key}": value
        for role in ("AUTHOR", "COMMITTER")
        for key, value in (
            ("NAME", "CI"),
            ("EMAIL", "ci@localhost"),
            ("DATE", "2000-01-01T00:00:00+00:00"),
        )
    }
    return subprocess.check_output(
        ["git", *args], text=True, env=os.environ | identity
    ).strip()


def main() -> None:
    base, head = checkout(
        os.environ["CI_PR_NUMBER"],
        os.environ["CI_PR_HEAD"],
        os.environ.get("CI_PINNED_BASE", ""),
        _git,
    )
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as target:
        target.write(f"CI_PR_BASE={base}\nCI_HEAD={head}\n")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as target:
        target.write(f"base={base}\n")


if __name__ == "__main__":
    main()
