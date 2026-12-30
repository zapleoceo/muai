"""Exercise the advisory review API for repositories without an automatic release rule."""
from __future__ import annotations

import pytest
from vera_shared.room import qa_submit


@pytest.fixture(autouse=True)
def legacy_review(monkeypatch: pytest.MonkeyPatch) -> None:
    # Default submission bypasses review; these suites cover the retained advisory branch.
    monkeypatch.setattr(qa_submit, "rule_for", lambda repo, pr: None)
