"""Ready reuse metadata rejects stale or incomplete source evidence."""
from __future__ import annotations

import importlib.util
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "ci_ready_proof", Path(__file__).parents[2] / "scripts/ci_ready_proof.py",
)
assert SPEC and SPEC.loader
proof = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proof)


def evidence():
    checkout = tuple(char * 40 for char in "abcd")
    merge, base, head, tree = checkout
    run = {"id": 12, "run_attempt": 2, "status": "completed", "conclusion": "success",
           "event": "pull_request", "path": proof.WORKFLOW, "head_sha": head,
           "repository": {"full_name": "zapleoceo/muai"},
           "head_repository": {"full_name": "zapleoceo/muai"}, "pull_requests": [{"number": 19}]}
    artifacts = [{"id": index, "name": name, "expired": False,
                  "expires_at": "2027-01-02T00:00:00Z", "workflow_run": {"id": 12}}
                 for index, name in enumerate([
                     f"qa-checkout-2-{merge}-{base}-{head}-{tree}", f"qa-source-pr-2-19-{head}",
                 ], 1)]
    return run, deepcopy(run), artifacts, {
        "repo": "zapleoceo/muai", "pr": 19, "checkout": checkout,
        "now": datetime(2026, 12, 31, tzinfo=UTC),
    }


def test_exact_metadata_is_eligible():
    run, attempt, artifacts, args = evidence()
    assert proof.eligible(run, attempt, artifacts, **args)


@pytest.mark.parametrize("field,value", [
    ("conclusion", "failure"), ("conclusion", "cancelled"), ("status", "in_progress"),
    ("run_attempt", 3), ("head_sha", "e" * 40), ("path", "other.yml"),
    ("event", "push"), ("pull_requests", []),
    ("head_repository", {"full_name": "other/muai"}),
])
@pytest.mark.parametrize("target", [0, 1])
def test_run_and_attempt_must_remain_green_and_bound(field, value, target):
    run, attempt, artifacts, args = evidence()
    (run, attempt)[target][field] = value
    assert not proof.eligible(run, attempt, artifacts, **args)


@pytest.mark.parametrize("slot", range(4))
def test_independently_fetched_checkout_moved(slot):
    run, attempt, artifacts, args = evidence()
    checkout = list(args["checkout"])
    checkout[slot] = "e" * 40
    args["checkout"] = tuple(checkout)
    assert not proof.eligible(run, attempt, artifacts, **args)


@pytest.mark.parametrize("case", ["missing", "duplicate", "expired", "late", "unbound", "invalid"])
def test_unusable_receipt(case):
    run, attempt, artifacts, args = evidence()
    if case == "missing":
        artifacts.pop()
    elif case == "duplicate":
        artifacts.append(deepcopy(artifacts[0]))
    elif case == "expired":
        artifacts[0]["expired"] = True
    elif case == "late":
        artifacts[0]["expires_at"] = "2026-12-30T00:00:00Z"
    elif case == "unbound":
        artifacts[0]["workflow_run"]["id"] = 13
    else:
        artifacts[0]["expires_at"] = "invalid"
    assert not proof.eligible(run, attempt, artifacts, **args)
