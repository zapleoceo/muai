"""Причина сбоя распознавания переживает разбор, на живом Postgres."""
from __future__ import annotations

import pytest
from test_triage_group_batch_pg import pg_db, pytestmark  # noqa: F401
from test_triage_retry_pg import _add, _get, model  # noqa: F401


@pytest.mark.asyncio
async def test_the_reason_stays_after_triage_and_goes_after_a_success(pg_db, model, monkeypatch):  # noqa: F811
    from brain_triage.worker import process_pending
    from media_worker import repository as repo
    monkeypatch.setattr(repo, "get_session", pg_db)
    model.return_value = {"importance": 1}
    eid = await _add(pg_db, source="telegram", triage_status="media_pending",
                     metadata_={"media_kind": "photo", "media_retry_count": 2})
    [row] = await repo._claim_batch(1)
    await repo._on_failure(eid, row["metadata"], "vision: broker 503: secret words")
    await process_pending()
    done = await _get(pg_db, eid)
    assert (done.triage_status, done.triage_error) == ("done", None)
    assert done.metadata_["media_failure_code"] == "vision_http_503" and done.metadata_["media_failed_at"]
    assert "secret" not in str(done.metadata_)

    again = await _add(pg_db, source="telegram", triage_status="media_pending", metadata_=done.metadata_)
    await repo._on_success(again, {}, "TOTAL", {"media_recognition": "ok_broker"})
    assert not {"media_failure_code", "media_failed_at"} & (await _get(pg_db, again)).metadata_.keys()
