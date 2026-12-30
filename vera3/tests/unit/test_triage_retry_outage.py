"""Outage retries leave the bounded event failure policy intact."""
from datetime import datetime, timedelta

from brain_triage.retry_policy import after_failure, after_outage


def test_twenty_outage_retries_preserve_budget_and_cap_delay():
    start = datetime(2026, 1, 1)
    for n in range(20):
        now = start + timedelta(minutes=n * 30)
        result = after_outage(start, now, job_running=False)
        delay = result["triage_next_retry_at"] - now
        assert result["triage_status"] == "pending" and "triage_retry_count" not in result
        assert delay == timedelta(seconds=min(900, max(30, n * 180)))
    assert after_failure(20, start)["triage_status"] == "dead"
