"""Delivery is split by duty. The set of functions, their signatures and the timings stay as before the split."""
import inspect
from datetime import timedelta
from pathlib import Path

import pytest
from vera_shared.inbox.delivery import (
    delivery,
    delivery_accept,
    delivery_hold,
    delivery_issue,
    delivery_pm,
    delivery_reoffer,
    delivery_reroute,
    delivery_safety,
    delivery_wait,
)
from vera_shared.office import common_pool

MODULES = (delivery, delivery_accept, delivery_hold, delivery_issue, delivery_pm, delivery_reoffer,
           delivery_reroute, delivery_safety, delivery_wait)
# Every function of the former delivery.py and the only module that defines it now.
PLACES = {
    "issue": delivery_issue, "_record_sent": delivery_issue, "issue_initial_pm": delivery_issue,
    "_safe": delivery_safety, "_private_wait": delivery_safety, "_lease_proof": delivery_safety,
    "_accepted": delivery_accept,
    "shared": delivery_hold, "_withdrawn": delivery_hold, "_hold": delivery_hold,
    "_deliver_pm": delivery_pm, "_complete_pm_issue": delivery_pm,
    "_warn_owner": delivery_reroute, "_unfit_name": delivery_reroute, "_reroute": delivery_reroute,
    "_role": delivery_reroute, "_retry_automatic": delivery_reroute,
    "_wait_with_server": delivery_wait,
    "_recover_offer": delivery_reoffer,
    "_advance": delivery, "deliver": delivery,
}
# Called from other modules and tests. Parameter names, kinds and defaults are the contract.
SIGNATURES = {
    "issue": [("db", "POSITIONAL_OR_KEYWORD", None), ("task", "POSITIONAL_OR_KEYWORD", None),
              ("attempt", "POSITIONAL_OR_KEYWORD", None), ("reserve", "KEYWORD_ONLY", False),
              ("recipient", "KEYWORD_ONLY", None), ("session", "KEYWORD_ONLY", None)],
    "issue_initial_pm": [("db", "POSITIONAL_OR_KEYWORD", None), ("task", "POSITIONAL_OR_KEYWORD", None),
                         ("recipient", "POSITIONAL_OR_KEYWORD", None), ("now", "POSITIONAL_OR_KEYWORD", None),
                         ("pool", "KEYWORD_ONLY", None)],
    "shared": [("db", "POSITIONAL_OR_KEYWORD", None), ("task", "POSITIONAL_OR_KEYWORD", None)],
    "deliver": [("ticket", "POSITIONAL_OR_KEYWORD", None), ("server_dispatcher", "KEYWORD_ONLY", False)],
    "_advance": [("db", "POSITIONAL_OR_KEYWORD", None), ("item", "POSITIONAL_OR_KEYWORD", None),
                 ("task", "POSITIONAL_OR_KEYWORD", None), ("now", "POSITIONAL_OR_KEYWORD", None),
                 ("server_dispatcher", "KEYWORD_ONLY", False)],
    "_safe": [("db", "POSITIONAL_OR_KEYWORD", None), ("task", "POSITIONAL_OR_KEYWORD", None),
              ("known_intake_wait", "KEYWORD_ONLY", False)],
    "_accepted": [("db", "POSITIONAL_OR_KEYWORD", None), ("task", "POSITIONAL_OR_KEYWORD", None),
                  ("now", "POSITIONAL_OR_KEYWORD", None), ("recipient", "KEYWORD_ONLY", None)],
    "_record_sent": [("db", "POSITIONAL_OR_KEYWORD", None), ("item", "POSITIONAL_OR_KEYWORD", None),
                     ("task", "POSITIONAL_OR_KEYWORD", None), ("now", "POSITIONAL_OR_KEYWORD", None),
                     ("attempt", "POSITIONAL_OR_KEYWORD", None), ("recipient", "KEYWORD_ONLY", None),
                     ("pool", "KEYWORD_ONLY", None), ("chosen", "KEYWORD_ONLY", None)],
}


def _own(module) -> set[str]:
    return {name for name, fn in inspect.getmembers(module, inspect.isfunction) if fn.__module__ == module.__name__}


def test_every_former_function_lives_in_exactly_one_module():
    found = {name: module for module in MODULES for name in _own(module)}
    assert {name: module.__name__ for name, module in found.items()} == {
        name: module.__name__ for name, module in PLACES.items()}
    assert sum(len(_own(module)) for module in MODULES) == len(PLACES)


def test_no_module_forwards_a_function_of_another():
    names = {module.__name__ for module in MODULES}
    for module in MODULES:
        for name, fn in inspect.getmembers(module, inspect.isfunction):
            assert fn.__module__ not in names - {module.__name__}, f"{module.__name__}.{name}"


@pytest.mark.parametrize("name", sorted(SIGNATURES))
def test_signatures_are_unchanged(name):
    params = inspect.signature(getattr(PLACES[name], name)).parameters.values()
    assert [(p.name, p.kind.name, None if p.default is p.empty else p.default) for p in params] == SIGNATURES[name]


def test_timings_and_directory_are_unchanged():
    assert timedelta(seconds=120) == delivery_issue.ACK
    assert timedelta(seconds=3) == delivery_issue.CHECK
    assert timedelta(seconds=15) == delivery_hold.HOLD_CHECK
    assert dict(common_pool.DIRECTORY) == delivery_issue.PRINCIPALS


@pytest.mark.parametrize("module", MODULES, ids=lambda module: module.__name__.rsplit(".", 1)[-1])
def test_each_module_is_short_and_not_empty(module):
    lines = Path(module.__file__).read_text(encoding="utf-8").splitlines()
    assert 0 < len(lines) <= 200 and _own(module)
