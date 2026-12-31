"""Publish a complete set of service images for the release commit.

Every image is tagged `<service>-<SHA>`. Only the services changed since the nearest published
ancestor are built, the others get the new tag on the same digest: their containers stay untouched.
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ci_docker_services import ROOT, SERVICE_DIR, _changed_paths, _selected_services

IMAGE = os.environ.get("IMAGE", "ghcr.io/zapleoceo/muai")
ANCESTORS = 20
PAUSES_S = (5, 15)  # the registry sometimes refuses a single push: 400 on 2026-12-31


def _ref(service: str, sha: str) -> str:
    return f"{IMAGE}:{service}-{sha}"


def _published(service: str, sha: str) -> bool:
    return subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", _ref(service, sha)], capture_output=True
    ).returncode == 0


def _changed(base: str, head: str, services: set[str]) -> set[str]:
    """Dockerfiles copy only from services/ and shared/, so nothing else changes an image."""
    paths = _changed_paths(base, head)
    if paths is not None:
        paths = [p for p in paths if p.startswith((SERVICE_DIR, "vera3/shared/", "vera3/.dockerignore"))]
    selected = _selected_services(paths, services)
    return services if selected is None else selected


def release_plan(head: str, services: set[str]) -> tuple[str | None, set[str]]:
    """The commit to take unchanged images from and the services to build."""
    log = ["git", "rev-list", "--first-parent", f"--max-count={ANCESTORS}", head]
    for commit in subprocess.check_output(log, cwd=ROOT, text=True).split():
        changed = _changed(commit, head, services)
        if all(_published(service, commit) for service in sorted(services - changed)):
            return commit, changed
    return None, services


def bake_file(head: str, base: str | None, services: set[str]) -> dict[str, object]:
    return {
        "group": {"default": {"targets": sorted(services)}},
        "target": {
            service: {
                "context": "vera3",
                "dockerfile": f"services/{service}/Dockerfile",
                "tags": [_ref(service, head)],
                "cache-from": [f"type=registry,ref={_ref(service, base)}"] if base else [],
                "cache-to": ["type=inline"],
            }
            for service in sorted(services)
        },
    }


def _push(command: list[str], **options) -> None:
    """Pushing the same tag again is safe, so one refusal must not cancel the release."""
    for pause in PAUSES_S:
        if subprocess.run(command, **options).returncode == 0:
            return
        print(f"Push failed, again in {pause} s", flush=True)
        time.sleep(pause)
    subprocess.run(command, check=True, **options)


def _build(plan: dict[str, object]) -> None:
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "docker-bake.json"
        file.write_text(json.dumps(plan), encoding="utf-8")
        _push(["docker", "buildx", "bake", "--file", str(file), "--push"], cwd=ROOT,
              env={**os.environ, "BUILDX_NO_DEFAULT_ATTESTATIONS": "1"})


def _retag(service: str, base: str, head: str) -> None:
    # Without prefer-index=false the copy gets a new digest and its container would restart.
    _push(["docker", "buildx", "imagetools", "create", "--prefer-index=false",
           "--tag", _ref(service, head), _ref(service, base)])


def main() -> None:
    head = os.environ["CI_HEAD"]
    services = {file.parent.name for file in (ROOT / SERVICE_DIR).glob("*/Dockerfile")}
    base, changed = release_plan(head, services)
    print(f"Build: {', '.join(sorted(changed)) or 'nothing'}; the rest from {base}", flush=True)
    if changed:
        _build(bake_file(head, base, changed))
    if base and base != head:
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda service: _retag(service, base, head), sorted(services - changed)))


if __name__ == "__main__":
    main()
