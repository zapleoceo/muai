"""Print `service image` for the planned Compose services that are built from this repository."""
from __future__ import annotations

import json
import sys
from pathlib import PurePosixPath


def release_images(config: dict, plan: str) -> list[tuple[str, str]]:
    """The image is named after the Dockerfile folder: finance, pult-worker and dashboard-reader run the dashboard image."""
    wanted = plan.split()
    return [
        (service, PurePosixPath(spec["build"]["dockerfile"]).parent.name)
        for service, spec in sorted(config["services"].items())
        if spec.get("build") and (plan == "*" or service in wanted)
    ]


if __name__ == "__main__":
    for pair in release_images(json.load(sys.stdin), sys.argv[1]):
        print(*pair)
