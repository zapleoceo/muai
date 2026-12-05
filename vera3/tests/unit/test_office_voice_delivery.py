"""Closed in Room does not imply delivered to the owner."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from dashboard.office_voice_delivery import (
    CHECK,
    DELIVERED,
    SENDING,
    voice_delivery_phase,
)

NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)
RECEIPT = {"owner": "executor", "state": "sent", "message_id": 8,
           "settled_at": "2030-01-01T11:59:59Z"}


@pytest.mark.parametrize(("state", "status", "source", "phase"), [
    ("opened", "opened", {}, SENDING),
    ("taken", "opened", {}, SENDING),
    ("result_pending", "opened", {"delivery": {"owner": "executor", "state": "claimed"}}, SENDING),
    ("result_error", "opened", {"result_errors": 4}, SENDING),
    ("result_error", "opened", {"result_errors": 5}, CHECK),
    ("result_error", "opened", {"result_errors": "oops"}, CHECK),
    ("result_review", "opened", {}, CHECK),
    ("result_unknown", "opened", {"delivery": {"owner": "executor", "state": "unknown"}}, CHECK),
    ("closed", "done", {"delivery": RECEIPT}, DELIVERED),
    ("closed", "done", {"delivery": {**RECEIPT, "message_id": 0}}, CHECK),
    ("closed", "done", {"delivery": {**RECEIPT, "message_id": True}}, CHECK),
    ("closed", "done", {"delivery": {**RECEIPT, "message_id": "8"}}, CHECK),
    ("closed", "done", {"delivery": {**RECEIPT, "settled_at": "bad"}}, CHECK),
    ("closed", "done", {"delivery": {**RECEIPT, "settled_at": "2030-01-01T12:00:01Z"}}, CHECK),
    ("closed", "done", {"delivery": {**RECEIPT, "owner": "brain"}}, None),
    ("closed", "done", {"delivery": {**RECEIPT, "owner": "another"}}, CHECK),
    ("result_review", "opened", {"result_review_reason": "delivery_cutoff"}, None),
    ("result_review", "done", {"result_review_reason": "legacy_brain_final"}, None),
    ("result_pending", "opened", {"delivery": RECEIPT}, CHECK),
    ("cancelled", "done", {}, CHECK),
    (None, "done", None, CHECK),
])
def test_voice_phase_requires_real_executor_receipt(state, status, source, phase):
    assert voice_delivery_phase(state, status, source, NOW, verified_source=True) == phase


def test_receipt_time_compares_in_utc():
    now = NOW.astimezone(timezone(timedelta(hours=7)))
    assert voice_delivery_phase("closed", "done", {"delivery": RECEIPT}, now, verified_source=True) == DELIVERED

def test_linked_executor_receipt_cannot_override_unverified_source():
    phase = voice_delivery_phase("closed", "done", {"delivery": RECEIPT}, NOW,
                                 verified_source=False)
    assert phase == CHECK
    assert voice_delivery_phase("opened", "opened", {}, NOW, verified_source=False) == CHECK
