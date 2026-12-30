"""Exercise image, configuration and replica drift without a Docker daemon."""
from __future__ import annotations

import json
import runpy
import subprocess
from pathlib import Path

import pytest

MODULE = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/ci_deploy_services.py"))
select = MODULE["changed_services"]
LABEL = MODULE["LABEL"]


@pytest.fixture
def runtime(monkeypatch):
    services = ["dashboard", "dispatcher", "pult-worker", "gateway", "mcp", "brain-triage"]
    config = {"name": "vera3", "services": {name: {} for name in services}}
    containers = {
        name: [{"Id": f"id-{name}", "Name": name, "Image": f"image-{name}",
                "Config": {"Labels": {f"{LABEL}config-hash": "cfg"}},
                "State": {"Status": "running", "StartedAt": "2026-12-29T10:00:00Z"}}]
        for name in services
    }
    images = {name: f"image-{name}" for name in services}
    hashes = dict.fromkeys(services, "cfg")

    def docker(*args):
        if args == ("compose", "config", "--format", "json"):
            return json.dumps(config)
        if args == ("compose", "config", "--services"):
            return "\n".join(services)
        if args == ("compose", "config", "--hash", "*"):
            return "\n".join(f"{name} {value}" for name, value in hashes.items())
        if args[:2] == ("image", "inspect"):
            return images[args[-1].removeprefix("vera3-")]
        if args[:2] == ("compose", "ps"):
            return " ".join(one["Id"] for one in containers[args[-1]])
        if args[0] == "inspect":
            return json.dumps([one for group in containers.values() for one in group if one["Id"] in args])
        raise AssertionError(args)

    monkeypatch.setitem(select.__globals__, "docker", docker)
    return config, containers, images, hashes


def test_documentation_change_preserves_every_container(runtime, capsys):
    assert select() == []
    assert capsys.readouterr().err.count("started-at=2026-12-29T10:00:00Z") == 6


def test_dashboard_images_only_select_dashboard_and_its_companions(runtime):
    _, _, images, _ = runtime
    for name in ("dashboard", "dispatcher", "pult-worker"):
        images[name] = "new"
    assert select() == ["dashboard", "dispatcher", "pult-worker"]


def test_configuration_change_only_selects_affected_service(runtime):
    runtime[3]["gateway"] = "new-config"
    assert select() == ["gateway"]


@pytest.mark.parametrize("drift", ["missing", "stopped", "image", "replicas", "oneoff"])
def test_missing_or_drifted_replica_is_reconciled(runtime, drift):
    config, containers, _, _ = runtime
    if drift == "missing":
        containers["brain-triage"] = []
    elif drift == "stopped":
        containers["brain-triage"][0]["State"]["Status"] = "exited"
    elif drift == "image":
        containers["brain-triage"][0]["Image"] = "stale"
    elif drift == "replicas":
        config["services"]["brain-triage"]["deploy"] = {"replicas": 2}
    else:
        containers["brain-triage"][0]["Config"]["Labels"][f"{LABEL}oneoff"] = "True"
    assert select() == ["brain-triage"]


def test_inactive_profile_is_not_selected(runtime):
    runtime[0]["services"]["finance"] = {"profiles": ["finance"]}
    assert select() == []


def test_unreadable_docker_state_aborts_instead_of_guessing(monkeypatch):
    def fail(*args):
        raise subprocess.CalledProcessError(1, args)
    monkeypatch.setitem(select.__globals__, "docker", fail)
    with pytest.raises(subprocess.CalledProcessError):
        select()


@pytest.mark.parametrize("paths", [
    ["vera3/docs/deploy-ops.md"],
    ["vera3/services/dashboard/src/dashboard/main.py"],
])
def test_image_plan_feeds_runtime_selection(runtime, paths):
    planner = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/ci_docker_services.py"))
    _, _, images, _ = runtime
    selected = planner["_selected_services"](paths, set(images))
    for image, aliases in planner["COMPOSE_ALIASES"].items():
        if image in selected:
            selected.update(alias for alias in aliases if alias in images)
    for name in selected:
        images[name] = "new"
    expected = ["dashboard", "dispatcher", "pult-worker"] if "dashboard" in selected else []
    assert select() == expected


def test_release_test_docker_supports_runtime_planner(tmp_path):
    import os

    from deploy_stack_kit import _DOCKER

    for folder in ("tags", "containers", "bin"):
        (tmp_path / folder).mkdir()
    for service in ("gateway", "worker"):
        (tmp_path / f"tags/vera3-{service}@latest").write_text("image\n")
        (tmp_path / f"containers/{service}").write_text("image\n")
    executable = tmp_path / "bin/docker"
    executable.write_text(_DOCKER.replace("__STATE__", str(tmp_path)))
    executable.chmod(0o755)
    script = Path(__file__).resolve().parents[2] / "scripts/ci_deploy_services.py"
    done = subprocess.run(
        ["python3", str(script)], capture_output=True, text=True, timeout=30,
        env={**os.environ, "PATH": f'{tmp_path / "bin"}:{os.environ["PATH"]}'},
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout == ""
    assert done.stderr.count("unchanged-container:") == 2
