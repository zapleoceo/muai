"""A successful rerun may retain only the source receipt of an earlier green attempt."""
from __future__ import annotations

import runpy
from pathlib import Path

import pytest

CHECKS = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/ci_reuse_tests.py"))
SHA = "a" * 40


@pytest.mark.parametrize("previous_sha,conclusion,attempt,expected", [
    (SHA, "success", 1, True),
    ("b" * 40, "success", 1, False),
    (SHA, "failure", 1, False),
    (SHA, "success", 2, False),
])
def test_source_receipt_requires_a_green_attempt_of_the_same_head(
    previous_sha, conclusion, attempt, expected,
):
    def fetch(path):
        prior = "/attempts/1/" in path
        return {"total_count": 1, "jobs": [{
            "name": "docs", "conclusion": conclusion if prior else "success",
            "run_attempt": attempt if prior else 2, "head_sha": previous_sha if prior else SHA,
        }]}

    assert CHECKS["_source_proof"](
        "/runs/7", {"run_attempt": 2}, 13, SHA, fetch, {f"qa-source-pr-1-13-{SHA}"},
    ) is expected


def test_other_pr_or_expired_attempt_cannot_establish_source():
    def fetch(path):
        assert "/attempts/" not in path
        return {"total_count": 1, "jobs": [{
            "name": "docs", "conclusion": "success", "run_attempt": 2, "head_sha": SHA,
        }]}

    for receipt in (f"qa-source-pr-1-14-{SHA}", f"qa-source-pr-3-13-{SHA}"):
        assert not CHECKS["_source_proof"]("/runs/7", {"run_attempt": 2}, 13, SHA, fetch, {receipt})
