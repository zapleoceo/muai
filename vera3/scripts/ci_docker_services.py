"""Select Docker images from the PR or production Git diff."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = "vera3/services/"
NON_IMAGE_PATHS = (
    "vera3/docs/",
    "vera3/scripts/ci_",
    "vera3/tests/",
)
NON_IMAGE_FILES = {
    "vera3/README.md",
    "vera3/STATUS.md",
    "vera3/infra/deploy.sh",
    "vera3/infra/deploy_cleanup.sh",
    "vera3/infra/deploy_detached.sh",
    "vera3/infra/deploy_entrypoint.sh",
    "vera3/infra/deploy_lock.sh",
    "vera3/infra/deploy_rollback.sh",
    "vera3/infra/deploy_rolling.sh",
    "vera3/infra/deploy_verify.sh",
}
COMPOSE_ALIASES = {"dashboard": ("finance", "pult-worker", "dashboard-reader")}


def _commit(revision: str) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
        cwd=ROOT,
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def _changed_paths(base: str, head: str) -> list[str] | None:
    try:
        base, head = _commit(base), _commit(head)
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, head],
            cwd=ROOT,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raw = subprocess.check_output(
            [
                "git",
                "diff",
                "--name-only",
                "--no-ext-diff",
                "--no-renames",
                "-z",
                base,
                head,
                "--",
                "vera3",
            ],
            cwd=ROOT,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def _selected_services(paths: list[str] | None, services: set[str]) -> set[str] | None:
    if paths is None:
        return None
    selected: set[str] = set()
    for path in paths:
        if path in NON_IMAGE_FILES or path.startswith(NON_IMAGE_PATHS):
            continue
        if path == "vera3/shared" or path.startswith("vera3/shared/"):
            selected.update(services - {"ingestor-whatsapp", "ingestor-zalo"})
            continue
        if not path.startswith(SERVICE_DIR):
            return None
        scope = PurePosixPath(path).parts
        if len(scope) < 3:
            return None
        service = scope[2]
        if service not in services:
            return None
        selected.add(service)
        if service == "dashboard" and "dispatcher" in services:
            # Dispatcher builds with a copy of the Dashboard sources.
            selected.add("dispatcher")
        if service == "dispatcher" and "dashboard" in services:
            # The Dashboard runs the same triage code while the service does not answer.
            selected.add("dashboard")
        if service == "brain-triage" and "dashboard" in services:
            # The Dashboard shows the triage rules from this package.
            selected.add("dashboard")
    return selected


def _build_inputs(paths: list[str] | None) -> list[str] | None:
    """What can break an image build of a pull request. Shared Python source is only copied into images,
    tests cover it; building every image for it takes most of the runners and holds up releases."""
    if paths is None:
        return None
    return [
        path
        for path in paths
        if path.startswith(SERVICE_DIR)
        or path == "vera3/.dockerignore"
        or (path.startswith("vera3/shared/") and not path.endswith(".py"))
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--format", choices=["ci", "compose"], default="ci")
    args = parser.parse_args()

    available = {file.parent.name for file in (ROOT / SERVICE_DIR).glob("*/Dockerfile")}
    if not available:
        parser.exit(1, "No service image definitions found\n")
    paths = _changed_paths(args.base, args.head)
    if args.format == "ci":
        paths = _build_inputs(paths)
    selected = _selected_services(paths, available)
    if args.format == "ci":
        print(json.dumps(sorted(available if selected is None else selected)))
    elif selected is None:
        print("*")
    else:
        aliases = {
            alias
            for image, names in COMPOSE_ALIASES.items()
            if image in selected
            for alias in names
        }
        for name in sorted(selected | aliases):
            print(name)


if __name__ == "__main__":
    main()
