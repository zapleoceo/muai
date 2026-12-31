"""Every release commit gets a complete set of images, only the changed ones are built."""
from __future__ import annotations

import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
import yaml

VERA3 = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(VERA3 / "scripts"))
import ci_publish_images as publish  # noqa: E402

SERVICES = {"dashboard", "gateway", "ingestor-whatsapp", "ingestor-zalo"}
CONSOLE = "vera3/services/dashboard/src/x.py"


@pytest.fixture
def history(monkeypatch):
    """head → parent → old; `paths` is the diff of each commit to head, `tags` the published images."""
    paths = {"head": [], "parent": [CONSOLE], "old": [CONSOLE, "vera3/services/gateway/src/y.py"]}
    tags: set[tuple[str, str]] = set()
    monkeypatch.setattr(publish.subprocess, "check_output", lambda *_, **__: "head\nparent\nold\n")
    monkeypatch.setattr(publish, "_changed_paths", lambda base, _head: paths[base])
    monkeypatch.setattr(publish, "_published", lambda service, sha: (service, sha) in tags)
    return paths, tags


def test_only_the_change_is_built_over_a_published_parent(history):
    history[1].update((s, "parent") for s in SERVICES)
    assert publish.release_plan("head", SERVICES) == ("parent", {"dashboard"})


def test_a_skipped_parent_adds_its_change_to_the_build(history):
    history[1].update((s, "old") for s in SERVICES)
    assert publish.release_plan("head", SERVICES) == ("old", {"dashboard", "gateway"})


def test_a_rerun_builds_nothing(history):
    history[1].update((s, "head") for s in SERVICES)
    assert publish.release_plan("head", SERVICES) == ("head", set())


def test_nothing_published_builds_everything(history):
    assert publish.release_plan("head", SERVICES) == (None, SERVICES)


@pytest.mark.parametrize(("path", "built"), [
    ("vera3/infra/migrations/200_a.sql", set()),
    ("vera3/infra/docker-compose.yml", set()),
    ("vera3/shared/vera_shared/db/repo.py", {"dashboard", "gateway"}),
    ("vera3/services/unknown/src/a.py", SERVICES),
])
def test_only_files_copied_into_images_cause_a_build(history, path, built):
    history[0]["parent"] = [path]
    assert publish._changed("parent", "head", SERVICES) == built


def test_failed_images_block_the_release():
    workflow = yaml.safe_load((VERA3.parent / ".github/workflows/deploy.yml").read_text(encoding="utf-8"))
    images, deploy, notify = (workflow["jobs"][name] for name in ("images", "deploy", "notify"))
    assert images["permissions"] == {"contents": "read", "packages": "write"}
    assert "github.event_name != 'pull_request'" in images["if"]
    assert "images" in deploy["needs"] and "needs.images.result == 'success'" in deploy["if"]
    assert "images" in notify["needs"]


@pytest.mark.parametrize(("codes", "fails"), [([0], False), ([1, 0], False), ([1, 1, 1], True)])
def test_one_refused_push_does_not_cancel_the_release(monkeypatch, codes, fails):
    left = list(codes)

    def run(command, check=False, **_):
        code = left.pop(0)
        if check and code:
            raise subprocess.CalledProcessError(code, command)
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(publish.subprocess, "run", run)
    monkeypatch.setattr(publish.time, "sleep", lambda _: None)
    with pytest.raises(subprocess.CalledProcessError) if fails else nullcontext():
        publish._retag("bot", "old", "head")
    assert not left
