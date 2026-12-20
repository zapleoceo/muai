"""Select the Vera images affected by a Git tree diff."""

import argparse
import json
import subprocess
import sys
from pathlib import PurePosixPath

PYTHON_IMAGES = frozenset(
    {
        "bot-telegram",
        "brain-search",
        "brain-triage",
        "dashboard",
        "dispatcher",
        "gateway",
        "ingestor-gmail",
        "ingestor-instagram",
        "ingestor-slack",
        "ingestor-telegram",
        "ingestor-trello",
        "mcp",
        "mcp-hub",
        "media-worker",
    }
)
IMAGES = PYTHON_IMAGES | {"ingestor-whatsapp"}
COMPOSE_ALIASES = {"dashboard": "finance"}


def select_images(paths: list[str]) -> frozenset[str]:
    images: set[str] = set()
    for path in paths:
        if path.startswith(("docs/", "vera3/docs/", "vera3/tests/")) or path in {
            "README.md",
            "vera3/README.md",
            "vera3/STATUS.md",
        }:
            continue
        if path.startswith("vera3/shared/"):
            images.update(PYTHON_IMAGES)
            continue

        parts = PurePosixPath(path).parts
        if len(parts) < 4 or parts[:2] != ("vera3", "services"):
            return IMAGES
        service = parts[2]
        if service not in IMAGES:
            return IMAGES
        images.add(service)
        if service == "dashboard":
            images.add("dispatcher")
    return frozenset(images)


def _commit(revision: str) -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}"],
        stderr=subprocess.DEVNULL,
        text=True,
    ).strip()


def changed_images(base: str, head: str) -> frozenset[str]:
    try:
        base_oid, head_oid = _commit(base), _commit(head)
        subprocess.check_call(
            ["git", "merge-base", "--is-ancestor", base_oid, head_oid],
            stderr=subprocess.DEVNULL,
        )
        # With rename detection off, changes on both sides of a move are planned.
        names = subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base_oid, head_oid],
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        print("No usable Git baseline. Selecting all images.", file=sys.stderr)
        return IMAGES
    paths = [
        part.decode("utf-8", errors="surrogateescape")
        for part in names.split(b"\0")
        if part
    ]
    return select_images(paths)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--format", choices=["ci", "compose"], default="ci")
    args = parser.parse_args()
    images = changed_images(args.base, args.head)
    if args.format == "ci":
        print(json.dumps(sorted(images)))
    elif images == IMAGES:
        print("*")
    else:
        aliases = {alias for image, alias in COMPOSE_ALIASES.items() if image in images}
        services = images | aliases
        for service in sorted(services):
            print(service)


if __name__ == "__main__":
    main()
