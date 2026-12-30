"""Deployment receipts must not depend on release switches or background results."""
from __future__ import annotations

import pytest
from vera_shared.office.deploy_runs import is_deploy_run


@pytest.mark.parametrize("repo", ["muai", "zapleoceo/muai", "AIbroker", "zapleoceo/aibroker"])
@pytest.mark.parametrize("title", ["Full tests of master", "Superseded background dispatch"])
def test_background_dispatch_is_separate_from_deployment(repo: str, title: str) -> None:
    assert not is_deploy_run(repo, {"event": "workflow_dispatch", "display_title": title})
    assert is_deploy_run(repo, {"event": "push", "display_title": title})


@pytest.mark.parametrize("repo", ["muai", "zapleoceo/aibroker", "zapleoceo/SIM", "unknown"])
def test_manual_deploy_remains_a_receipt(repo: str) -> None:
    assert is_deploy_run(repo, {"event": "workflow_dispatch", "display_title": "Deploy"})
    assert not is_deploy_run(repo, {"event": "pull_request", "display_title": "Deploy"})


def test_unrelated_workflow_title_does_not_change_other_repositories() -> None:
    assert is_deploy_run("zapleoceo/SIM", {
        "event": "workflow_dispatch", "display_title": "Full tests of master",
    })
