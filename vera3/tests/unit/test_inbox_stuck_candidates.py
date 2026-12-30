"""Discard settled inputs before paging without hiding old failures or pending owner answers."""
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from dashboard.console.inbox import flow, stuck
from test_inbox_dispatch import add, event
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.receipt_store import JOB, RECEIPT
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
@pytest.mark.parametrize("store", ["kv", "tables"])
async def test_only_candidates_reach_stuck_pages(sqlite_db, monkeypatch, store):
    monkeypatch.setenv("INBOX_STORE", store)
    monkeypatch.setattr(stuck, "PAGE", 2)
    old = utc_naive_now() - timedelta(days=6)
    receipts = {
        8: {"decision": "memory"},
        7: {"decision": "memory", "answer_unresolved": True},
        6: {"decision": "pending"},
        5: {},
    }
    rows = [event(i, at=old, received_at=old) for i in range(1, 9)]
    for i, receipt in receipts.items():
        if store == "kv":
            rows.append(Kv(kind=RECEIPT, id=str(i), body=receipt))
        else:
            rows.append(InboxItemRow(source_kind="event", source_ref=str(i), received_at=old,
                                     status="decided", kv_receipt=receipt))
    for i, state in zip([7, 6, 4, 3, 2, 1], ["decided", "manual", "excluded", "manual", "existing", "decided"]):
        rows.append(Kv(kind=JOB, id=str(i), body={"state": state}))
    await add(sqlite_db, *rows)
    assert len(await repo.events(since=old)) == 8
    jobs = AsyncMock(wraps=stuck._jobs)
    monkeypatch.setattr(stuck, "_jobs", jobs)
    report = await flow.flow_report(1)
    assert [call.args[0] for call in jobs.await_args_list] == [[7, 6], [5]]
    assert {row["id"]: row["stage"] for row in report["stuck"]["items"]} == {
        7: "answer_unresolved", 6: "no_attempt", 5: "no_job",
    }
