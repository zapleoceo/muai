"""Select enabled Compose services whose running image or configuration differs."""
from __future__ import annotations

import json
import subprocess
import sys

LABEL = "com.docker.compose."


def docker(*args: str) -> str:
    return subprocess.check_output(["docker", *args], text=True)


def changed_services() -> list[str]:
    config = json.loads(docker("compose", "config", "--format", "json"))
    enabled = docker("compose", "config", "--services").splitlines()
    hashes = dict(
        line.split() for line in docker("compose", "config", "--hash", "*").splitlines()
    )
    selected = []
    for service in enabled:
        spec = config["services"][service]
        ref = spec.get("image") or f'{config["name"]}-{service}'
        image = docker("image", "inspect", "--format", "{{.Id}}", ref).strip()
        if not image or service not in hashes:
            raise ValueError(f"Missing desired image or configuration hash: {service}")
        ids = docker("compose", "ps", "--all", "--quiet", service).split()
        containers = json.loads(docker("inspect", *ids)) if ids else []
        containers = [
            one for one in containers
            if one["Config"]["Labels"].get(f"{LABEL}oneoff", "").lower() != "true"
        ]
        replicas = spec.get("scale", spec.get("deploy", {}).get("replicas", 1))
        changed = len(containers) != replicas or any(
            one["Image"] != image
            or one["Config"]["Labels"].get(f"{LABEL}config-hash") != hashes[service]
            or one["State"]["Status"] != "running"
            for one in containers
        )
        if changed:
            selected.append(service)
        else:
            for one in containers:
                print(
                    f'unchanged-container: {one["Name"]} {one["Id"]} '
                    f'started-at={one["State"]["StartedAt"]}',
                    file=sys.stderr,
                )
    return selected


def main() -> None:
    try:
        selected = changed_services()
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError) as error:
        sys.exit(f"Cannot determine changed Compose services: {error}")
    for service in selected:
        print(service)


if __name__ == "__main__":
    main()
