"""Check the Docker plan for pure documentation, service and shared changes."""
from __future__ import annotations

import json
import runpy
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

VERA = Path(__file__).resolve().parents[2]
PLANNER = VERA / "scripts" / "ci_docker_services.py"
select = runpy.run_path(str(PLANNER))["_selected_services"]
early = runpy.run_path(str(PLANNER))["_early_build_needed"]
SERVICES = {"brain-triage", "dashboard", "dispatcher", "gateway", "ingestor-whatsapp", "ingestor-zalo"}


@pytest.mark.parametrize(("paths", "expected"), [
    ([], set()),
    (["vera3/docs/deploy-ops.md", "vera3/tests/unit/test_health.py"], set()),
    (
        ["vera3/infra/deploy.sh", "vera3/infra/deploy_entrypoint.sh", "vera3/infra/deploy_cleanup.sh",
         "vera3/infra/deploy_detached.sh", "vera3/infra/deploy_lock.sh", "vera3/infra/deploy_rollback.sh",
         "vera3/infra/deploy_rolling.sh", "vera3/infra/deploy_verify.sh",
         "vera3/scripts/ci_docker_services.py", "vera3/scripts/ci_install.sh",
         "vera3/scripts/ci_gate_docs.sh"],
        set(),
    ),
    (["vera3/services/gateway/src/gateway/main.py"], {"gateway"}),
    (
        ["vera3/services/dashboard/src/dashboard/console/static/js/api.js"],
        {"dashboard", "dispatcher"},
    ),
    (["vera3/services/dispatcher/src/server_dispatcher/decide.py"], {"dashboard", "dispatcher"}),
    (["vera3/services/brain-triage/src/brain_triage/prompts.py"], {"brain-triage", "dashboard"}),
    (["vera3/services/ingestor-whatsapp/package-lock.json"], {"ingestor-whatsapp"}),
    (["vera3/services/ingestor-zalo/client.mjs"], {"ingestor-zalo"}),
    (["vera3/shared/pyproject.toml"], SERVICES - {"ingestor-whatsapp", "ingestor-zalo"}),
])
def test_early_image_builds_only_include_affected_services(paths, expected):
    assert select(paths, SERVICES) == expected


@pytest.mark.parametrize("paths", [
    None,
    ["vera3/infra/docker-compose.yml"],
    ["vera3/services/gateway/Dockerfile"],
    ["vera3/services/new-service/src/app.py"],
    ["vera3/.dockerignore"],
])
def test_common_or_unresolved_inputs_check_all_images(paths):
    assert select(paths, SERVICES) is None


def test_current_dockerfiles_copy_only_inputs_covered_by_the_plan():
    dockerfiles = sorted((VERA / "services").glob("*/Dockerfile"))
    images = {source.parent.name for source in dockerfiles}
    assert images
    for dockerfile in dockerfiles:
        image = dockerfile.parent.name
        for line in dockerfile.read_text(encoding="utf-8").splitlines():
            op, _, arguments = line.strip().partition(" ")
            if op.upper() not in {"COPY", "ADD"}:
                continue
            sources = shlex.split(arguments)[:-1]
            assert sources, dockerfile
            for source in sources:
                parts = source.split("/")
                assert parts[0] in {"shared", "services"}, (dockerfile, source)
                selected = select([f"vera3/{source}"], images)
                assert image in selected, (dockerfile, source)


def test_compose_alias_points_to_dashboard_dockerfile():
    compose_path = VERA / "infra" / "docker-compose.yml"
    services = yaml.safe_load(compose_path.read_text(encoding="utf-8"))["services"]
    same = {name for name, one in services.items() if one.get("build") == services["dashboard"]["build"]}
    assert same - {"dashboard"} == set(runpy.run_path(str(PLANNER))["COMPOSE_ALIASES"]["dashboard"]) == {"finance", "pult-worker"}


@pytest.mark.parametrize("output", ("ci", "compose"))
def test_cli_uses_full_build_when_base_is_invalid(output):
    result = subprocess.check_output(
        [sys.executable, str(PLANNER), "missing-commit", "HEAD", "--format", output],
        text=True,
    ).strip()
    if output == "compose":
        assert result == "*"
    else:
        dockerfiles = (VERA / "services").glob("*/Dockerfile")
        assert json.loads(result) == sorted(path.parent.name for path in dockerfiles)


@pytest.mark.parametrize(("branch", "paths", "needed"), [
    ("release/20261224-010000", ["vera3/shared/vera_shared/a.py"], True),
    ("", ["vera3/shared/vera_shared/a.py"], True),
    ("claude/topic", ["vera3/shared/vera_shared/a.py"], False),
    ("claude/topic", ["vera3/shared/pyproject.toml"], True),
    ("claude/topic", ["vera3/services/gateway/Dockerfile"], True),
    ("claude/topic", None, True),
])
def test_images_are_checked_once_per_release_batch(branch, paths, needed):
    assert early(branch, paths) is needed
