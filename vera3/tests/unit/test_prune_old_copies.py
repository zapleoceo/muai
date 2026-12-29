"""prune/old_copies.sh: две копии в репозиториях из списка; прочие репозитории, теги и контейнеры не трогаются."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="нужен sh")

SCRIPT = Path(__file__).resolve().parents[2] / "infra" / "prune" / "old_copies.sh"
_DOCKER = """#!/bin/sh
D=$(dirname "$0")
case "$1" in
  ps) [ -e "$D/fail_ps" ] && exit 1; echo c1 ;;
  inspect) cat "$D/used" ;;
  image) awk -F'|' -v ref="${5}" '$2 ":" $3 == ref { print $4 }' "$D/images"
         [ -e "$D/retagged" ] && echo moved; : ;;
  images) cat "$D/images" ;;
  rmi) echo "$2" >> "$D/removed" ;;
esac
"""


def _run(tmp_path: Path, images: list[tuple[int, str, str, str]], used: str = "run", **env: str | None) -> set[str]:
    (tmp_path / "docker").write_bytes(_DOCKER.encode())
    (tmp_path / "docker").chmod(0o755)
    rows = "".join(f"2026-12-{day:02d} 10:00:00 +0000 UTC|{repo}|{tag}|{image}\n" for day, repo, tag, image in images)
    (tmp_path / "images").write_bytes(rows.encode())
    (tmp_path / "used").write_bytes(f"used|{used}\n".encode())
    path = f"{tmp_path.as_posix()}{os.pathsep}{os.environ['PATH']}"
    merged = {**os.environ, "PATH": path, "IMAGE_PRUNE_REPOS": "academy-api aibroker-api aibroker-agent-worker", **env}
    subprocess.run(["sh", SCRIPT.as_posix()], env={k: v for k, v in merged.items() if v is not None},
                   capture_output=True, timeout=60, check=False)
    removed = tmp_path / "removed"
    return set(removed.read_text(encoding="utf-8").split()) if removed.exists() else set()


_ACADEMY = [(27, "academy-api", "latest", "run"), (27, "academy-api", "aaaaaaa", "run"),
            (26, "academy-api", "previous", "v3"), (26, "academy-api", "bbbbbbb", "v3"),
            (25, "academy-api", "ccccccc", "v2"), (24, "academy-api", "ddddddd", "v1")]


def test_two_newest_copies_stay_per_repository(tmp_path: Path) -> None:
    images = [*_ACADEMY, (23, "aibroker-agent-worker", "cli-1.0", "w1"), (22, "aibroker-agent-worker", "cli-0.9", "w0"),
              (21, "aibroker-agent-worker", "rollback-abc", "w-1"),
              (28, "aibroker-agent-worker", "latest", "run")]
    assert _run(tmp_path, images) == {"academy-api:ddddddd", "aibroker-agent-worker:rollback-abc"}


def test_previous_outranks_a_newer_build(tmp_path: Path) -> None:
    images = [(27, "api", "111111a", "new"), (26, "api", "222222b", "mid"), (20, "api", "previous", "old"),
              (28, "api", "latest", "run")]
    assert _run(tmp_path, images, IMAGE_PRUNE_REPOS="api") == {"api:222222b"}


def test_vera_foreign_tags_and_container_images_are_left_alone(tmp_path: Path) -> None:
    images = [*((day, "vera3-gateway", f"rollback-{day}", f"g{day}") for day in (1, 2, 3)),
              (5, "pgvector/pgvector", "pg16", "p1"), (4, "sniffer", "local", "s1"), (3, "x", "v2.3.7", "x1"),
              (2, "y", "20261201", "d1"), (2, "y", "20261101", "d2"), (1, "y", "20261001", "d3"),
              (10, "studio", "latest", "run"), (9, "studio", "111111a", "a"), (8, "studio", "222222b", "b"), (7, "studio", "333333c", "stopped")]
    assert _run(tmp_path, images, used="stopped", IMAGE_PRUNE_REPOS="studio") == set()


def test_number_is_configurable(tmp_path: Path) -> None:
    assert _run(tmp_path, _ACADEMY, IMAGE_ROLLBACK_KEEP="1") == {"academy-api:ccccccc", "academy-api:ddddddd"}


@pytest.mark.parametrize("env", [{"IMAGE_ROLLBACK_KEEP": "two"}, {"IMAGE_ROLLBACK_KEEP": "0"}, {}])
def test_nothing_is_removed_when_unsure(tmp_path: Path, env: dict[str, str]) -> None:
    if not env:
        (tmp_path / "fail_ps").touch()
    assert _run(tmp_path, _ACADEMY, **env) == set()


def test_only_listed_repositories_with_a_latest_are_touched(tmp_path: Path) -> None:
    other = [(day, "sim-backend", f"rollback-{day}", f"s{day}") for day in (1, 2, 3)]
    no_latest = [(day, "aibroker-api", f"rollback-{day}", f"b{day}") for day in (1, 2, 3)]
    assert _run(tmp_path, [(9, "sim-backend", "latest", "run"), *other, *no_latest]) == set()


def test_a_tag_moved_meanwhile_is_kept(tmp_path: Path) -> None:
    (tmp_path / "retagged").touch()
    assert _run(tmp_path, _ACADEMY) == set()


def test_the_shipped_manifest_cleans_only_the_four_agreed_repositories(tmp_path: Path) -> None:
    """The compose file passes no IMAGE_PRUNE_REPOS, so production reads the list of retention.sh."""
    agreed = ("academy-api", "aibroker-api", "aibroker-agent-worker", "aibroker-agent-opencode")
    images = [(day, repo, tag, f"{repo}-{tag}")
              for repo in (*agreed, "sim-backend", "sniffer")
              for day, tag in ((28, "latest"), (20, "previous"), (27, "aaaaaaa"), (26, "bbbbbbb"), (25, "busy123"),
                               (24, "before-20261229"))]
    images.append((23, "aibroker-api", "ccccccc", "running"))
    assert _run(tmp_path, images, used="running", IMAGE_PRUNE_REPOS=None) == {f"{repo}:bbbbbbb" for repo in agreed}


def test_an_empty_manifest_switches_the_cleanup_off(tmp_path: Path) -> None:
    assert _run(tmp_path, _ACADEMY, IMAGE_PRUNE_REPOS="") == set()

