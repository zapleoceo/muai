"""Check the Docker plan for pure documentation, service and shared changes."""

from __future__ import annotations

import json
import runpy
import shlex
import sys
from pathlib import Path

import pytest
import yaml

VERA = Path(__file__).resolve().parents[2]
PLANNER = VERA / "scripts" / "ci_docker_services.py"
select = runpy.run_path(str(PLANNER))["_selected_services"]
SERVICES = {
    "brain-triage",
    "dashboard",
    "dispatcher",
    "gateway",
    "ingestor-whatsapp",
    "ingestor-zalo",
    "torrent-search",
}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ([], set()),
        (["vera3/docs/deploy-ops.md", "vera3/tests/unit/test_health.py"], set()),
        (
            [
                "vera3/infra/deploy.sh",
                "vera3/infra/deploy_entrypoint.sh",
                "vera3/infra/deploy_cleanup.sh",
                "vera3/infra/deploy_detached.sh",
                "vera3/infra/deploy_lock.sh",
                "vera3/infra/deploy_rollback.sh",
                "vera3/infra/deploy_rolling.sh",
                "vera3/infra/deploy_verify.sh",
                "vera3/scripts/ci_docker_services.py",
                "vera3/scripts/ci_install.sh",
                "vera3/scripts/ci_gate_docs.sh",
            ],
            set(),
        ),
        (["vera3/services/gateway/src/gateway/main.py"], {"gateway"}),
        (["vera3/services/torrent-search/smoke.py"], {"torrent-search"}),
        (["vera3/services/gateway/Dockerfile"], {"gateway"}),
        (["vera3/services/gateway/.dockerignore"], {"gateway"}),
        (["vera3/services/dashboard/Dockerfile"], {"dashboard", "dispatcher"}),
        (
            ["vera3/services/dashboard/src/dashboard/console/static/js/api.js"],
            {"dashboard", "dispatcher"},
        ),
        (
            ["vera3/services/dispatcher/src/server_dispatcher/decide.py"],
            {"dashboard", "dispatcher"},
        ),
        (
            ["vera3/services/brain-triage/src/brain_triage/prompts.py"],
            {"brain-triage", "dashboard"},
        ),
        (["vera3/services/ingestor-whatsapp/package-lock.json"], {"ingestor-whatsapp"}),
        (["vera3/services/ingestor-zalo/client.mjs"], {"ingestor-zalo"}),
        (
            ["vera3/shared/pyproject.toml"],
            SERVICES - {"ingestor-whatsapp", "ingestor-zalo"},
        ),
    ],
)
def test_early_image_builds_only_include_affected_services(paths, expected):
    assert select(paths, SERVICES) == expected


@pytest.mark.parametrize(
    "paths",
    [
        None,
        ["vera3/infra/docker-compose.yml"],
        ["vera3/services/new-service/src/app.py"],
        ["vera3/.dockerignore"],
    ],
)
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
    same = {
        name
        for name, one in services.items()
        if one.get("build") == services["dashboard"]["build"]
    }
    assert (
        same - {"dashboard"}
        == set(runpy.run_path(str(PLANNER))["COMPOSE_ALIASES"]["dashboard"])
        == {"finance", "pult-worker"}
    )


@pytest.mark.parametrize("output", ("ci", "compose"))
def test_cli_uses_full_build_when_base_is_invalid(output, monkeypatch, capsys):
    main = runpy.run_path(str(PLANNER))["main"]
    monkeypatch.setitem(main.__globals__, "_changed_paths", lambda *_: None)
    monkeypatch.setattr(
        sys, "argv", [str(PLANNER), "missing-commit", "HEAD", "--format", output]
    )
    main()
    result = capsys.readouterr().out.strip()
    if output == "compose":
        assert result == "*"
    else:
        dockerfiles = (VERA / "services").glob("*/Dockerfile")
        assert json.loads(result) == sorted(path.parent.name for path in dockerfiles)


@pytest.mark.parametrize(
    "branch", ["office/topic", "claude/topic", "release/20261230", ""]
)
@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["vera3/services/torrent-search/smoke.py"], ["torrent-search"]),
        (
            ["vera3/services/torrent-search/src/torrent_search/main.py"],
            ["torrent-search"],
        ),
        (["vera3/services/torrent-search/Dockerfile"], ["torrent-search"]),
        (["vera3/docs/deploy-ops.md"], []),
        (["vera3/tests/unit/test_ci_docker_services.py"], []),
        (["vera3/shared/vera_shared/db/repo.py"], None),
    ],
)
def test_every_pr_builds_affected_images(branch, paths, expected, monkeypatch, capsys):
    main = runpy.run_path(str(PLANNER))["main"]
    monkeypatch.setitem(main.__globals__, "_changed_paths", lambda *_: paths)
    monkeypatch.setenv("CI_HEAD_REF", branch)
    monkeypatch.setattr(sys, "argv", [str(PLANNER), "base", "head"])
    main()
    result = json.loads(capsys.readouterr().out)
    if expected is None:
        expected = sorted(
            file.parent.name
            for file in (VERA / "services").glob("*/Dockerfile")
            if file.parent.name not in {"ingestor-whatsapp", "ingestor-zalo"}
        )
    assert result == expected


def test_pr_build_runs_planned_dockerfile_and_propagates_failure():
    source = VERA.parent / ".github/workflows/deploy.yml"
    workflow = yaml.safe_load(source.read_text())
    jobs = workflow["jobs"]
    plan, build = jobs["image-plan"], jobs["build"]
    assert "static_only != 'true'" in plan["if"]
    assert "github.event_name == 'pull_request'" in build["if"]
    assert "needs.image-plan.result == 'success'" in build["if"]
    assert "needs.image-plan.outputs.services != '[]'" in build["if"]
    assert build["needs"] == "image-plan"
    assert (
        build["strategy"]["matrix"]["service"]
        == "${{ fromJSON(needs.image-plan.outputs.services) }}"
    )
    assert build["strategy"]["fail-fast"] is False
    assert not build.get("continue-on-error")
    step = next(
        s
        for s in build["steps"]
        if s.get("uses", "").startswith("docker/build-push-action@")
    )
    assert not step.get("continue-on-error")
    assert "if" not in step
    assert step["with"]["context"] == "vera3"
    assert step["with"]["file"] == "vera3/services/${{ matrix.service }}/Dockerfile"
    assert step["with"]["push"] is False
    assert step["with"]["cache-from"] == "type=gha,scope=${{ matrix.service }}"
