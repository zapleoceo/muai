"""Select early Docker builds from the exact PR diff."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
SERVICE_DIR = "vera3/services/"
NON_IMAGE_PATHS = (
    "vera3/docs/",
    "vera3/tests/",
)
NON_IMAGE_FILES = {
    "vera3/infra/deploy_entrypoint.sh",
    "vera3/scripts/ci_docker_services.py",
    "vera3/scripts/ci_install.sh",
}


def _changed_paths(base: str, head: str) -> list[str] | None:
    try:
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", base, head], cwd=ROOT,
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        raw = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--", "vera3"],
            cwd=ROOT, stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return None
    return [os.fsdecode(path) for path in raw.split(b"\0") if path]


def _selected_services(paths: list[str] | None, services: set[str]) -> list[str]:
    if paths is None:
        return sorted(services)
    selected: set[str] = set()
    for path in paths:
        if path in NON_IMAGE_FILES or path.startswith(NON_IMAGE_PATHS):
            continue
        if not path.startswith(SERVICE_DIR):
            return sorted(services)
        scope = PurePosixPath(path).parts
        service = scope[2]
        # Dockerfiles define shared build inputs and may add cross-service copies.
        if service not in services or scope[-1] in ("Dockerfile", ".dockerignore"):
            return sorted(services)
        selected.add(service)
        if service == "dashboard" and "dispatcher" in services:
            selected.add("dispatcher")  # Dispatcher builds its Dashboard dependency from source.
    return sorted(selected)


if __name__ == "__main__":
    available = {file.parent.name for file in (ROOT / SERVICE_DIR).glob("*/Dockerfile")}
    if not available:
        sys.exit("No service image definitions found")
    print(json.dumps(_selected_services(_changed_paths(*sys.argv[1:]), available)))
