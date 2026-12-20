"""Exercise image selection against actual Dockerfiles and Git tree diffs."""

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

VERA = Path(__file__).resolve().parents[2]
PLANNER = VERA / "scripts" / "ci_build_plan.py"


def _plan(repo, base, head, output="ci"):
    return subprocess.run(
        [sys.executable, str(PLANNER), base, head, "--format", output],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def _commit(repo, message, *paths):
    for relative in paths:
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(message, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=CI",
        "-c",
        "user.email=ci@example.test",
        "commit",
        "-qm",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def build_repo(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "master")
    return tmp_path, _commit(tmp_path, "initial", "vera3/README.md")


def _dockerfiles():
    return {path.parent.name for path in (VERA / "services").glob("*/Dockerfile")}


def test_matrix_covers_each_compose_dockerfile_once(build_repo):
    repo, base = build_repo
    all_ci = json.loads(_plan(repo, "", base).stdout)
    assert sorted(set(all_ci)) == all_ci
    assert set(all_ci) == _dockerfiles()

    compose_path = VERA / "infra" / "docker-compose.yml"
    services = yaml.safe_load(compose_path.read_text(encoding="utf-8"))["services"]
    build_services = {name for name, config in services.items() if "build" in config}
    assert _plan(repo, "", base, "compose").stdout.strip() == "*"
    assert build_services == set(all_ci) | {"finance"}
    assert services["finance"]["build"] == services["dashboard"]["build"]

    head = _commit(repo, "shared changes", "vera3/shared/vera_shared/example.py")
    planned = _plan(repo, base, head, "compose").stdout.splitlines()
    assert set(planned) == build_services - {"ingestor-whatsapp"}


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("vera3/docs/note.md", set()),
        ("vera3/tests/unit/test_example.py", set()),
        ("vera3/services/dashboard/src/ui file.js", {"dashboard", "dispatcher"}),
        ("vera3/services/ingestor-whatsapp/tests/example.mjs", {"ingestor-whatsapp"}),
        ("vera3/shared/vera_shared/example.py", _dockerfiles() - {"ingestor-whatsapp"}),
        ("vera3/infra/docker-compose.yml", _dockerfiles()),
        ("vera3/services/future-service/config.toml", _dockerfiles()),
        (".github/workflows/deploy.yml", _dockerfiles()),
    ],
)
def test_selects_affected_dockerfiles(build_repo, path, expected):
    repo, base = build_repo
    head = _commit(repo, "change a file", path)
    assert set(json.loads(_plan(repo, base, head).stdout)) == expected


def test_uses_both_paths_of_a_move_and_includes_finance_alias(build_repo):
    repo, initial = build_repo
    before = "vera3/services/dashboard/src/example.py"
    base = _commit(repo, "add dashboard source", before)
    after = "vera3/services/gateway/src/example.py"
    (repo / after).parent.mkdir(parents=True)
    _git(repo, "mv", before, after)
    head = _commit(repo, "move dashboard source")
    assert _plan(repo, base, head, "compose").stdout.splitlines() == [
        "dashboard",
        "dispatcher",
        "finance",
        "gateway",
    ]
    assert json.loads(_plan(repo, initial, head).stdout) == ["gateway"]


def test_unknown_or_non_ancestor_baseline_selects_all(build_repo):
    repo, base = build_repo
    _git(repo, "checkout", "-qb", "other")
    other = _commit(repo, "other branch", "vera3/docs/other.md")
    _git(repo, "checkout", "-q", "master")
    head = _commit(repo, "change a test", "vera3/tests/unit/test_example.py")
    for revision in ("", "unknown", other):
        assert set(json.loads(_plan(repo, revision, head).stdout)) == _dockerfiles()
