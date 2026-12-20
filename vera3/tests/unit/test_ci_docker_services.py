"""Check the Docker plan for pure documentation, service and shared changes."""
from __future__ import annotations

import runpy
import shlex
from pathlib import Path

import pytest

VERA = Path(__file__).resolve().parents[2]
select = runpy.run_path(str(VERA / "scripts" / "ci_docker_services.py"))["_selected_services"]
SERVICES = {"dashboard", "dispatcher", "gateway", "ingestor-whatsapp"}


@pytest.mark.parametrize(("paths", "expected"), [
    ([], []),
    (["vera3/docs/deploy-ops.md", "vera3/tests/unit/test_health.py"], []),
    (["vera3/infra/deploy_entrypoint.sh", "vera3/scripts/ci_docker_services.py", "vera3/scripts/ci_install.sh"], []),
    (["vera3/services/gateway/src/gateway/main.py"], ["gateway"]),
    (["vera3/services/dashboard/src/dashboard/console/static/js/api.js"], ["dashboard", "dispatcher"]),
    (["vera3/services/ingestor-whatsapp/package-lock.json"], ["ingestor-whatsapp"]),
])
def test_early_image_builds_only_include_affected_services(paths, expected):
    assert select(paths, SERVICES) == expected


@pytest.mark.parametrize("paths", [
    None,
    ["vera3/shared/pyproject.toml"],
    ["vera3/infra/docker-compose.yml"],
    ["vera3/services/gateway/Dockerfile"],
    ["vera3/services/new-service/src/app.py"],
    ["vera3/.dockerignore"],
])
def test_common_or_unresolved_inputs_check_all_images(paths):
    assert select(paths, SERVICES) == sorted(SERVICES)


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
                assert (parts[0] == "shared" or parts[0] == "services"), (dockerfile, source)
                selected = select([f"vera3/{source}"], images)
                assert image in selected, (dockerfile, source)
