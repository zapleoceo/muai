from __future__ import annotations

import pytest
from dashboard.console import protected


@pytest.mark.parametrize("project", ["SIM", "sim", " Veranda ", "Sniffer", "SnifferBot", "Sniffer-Bot",
                                     "sniffer_bot", "Сим", "веранда"])
def test_exact_project_names_are_protected(project):
    assert protected.is_protected_task(project, "T-1")


@pytest.mark.parametrize("project", ["Simulator", "SIM-lite", "Snifferish", "Veranda-docs",
                                     "Vera", "AIbroker", "Office", "", None])
def test_look_alike_projects_are_not_protected(project):
    assert not protected.is_protected_task(project, "T-1")


def test_vb_task_prefix_is_protected_whatever_the_project():
    assert protected.is_protected_task("Vera", "vb-42")
    assert protected.is_protected_task(None, "vb-1")
    assert not protected.is_protected_task("Vera", "xvb-42")


def test_guard_keys_match_by_project_segment_not_by_prefix():
    assert protected.is_protected_guard("sim_live_call_deploy")
    assert not protected.is_protected_guard("simulation_guard")
    assert not protected.is_protected_guard("money_and_secrets")
    assert not protected.is_protected_guard("task_janitor")
