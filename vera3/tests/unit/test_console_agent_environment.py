"""Паспорт сессии связан с конкретной арендой, а не со всеми агентами одного подключения."""
from datetime import timedelta

import pytest
from dashboard.console.overview import overview
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.db.models_room_lease import RoomLeaseInstanceRow
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_registry_metadata_requires_live_instance_epoch_and_principal(sqlite_db):
    now = utc_naive_now()
    async with sqlite_db() as db:
        for ident, epoch in [("one", 1), ("two", 2), ("stale", 1)]:
            db.add(RoomLeaseInstanceRow(instance_id=ident, principal="dot", epoch=epoch,
                                        secret_sha256="private_hash", client_info={"token": "private_info"}))
            await db.flush()
            db.add(OfficeExecutorRow(executor_id=ident, principal="dot", epoch=2 if ident == "stale" else epoch,
                                     runtime="Codex", machine="Laptop", account="private_account"))
        for n, (agent, session, instance, epoch) in enumerate([
            ("dot", "Local", "one", 1), ("dot", "Local", "one", 1),
            ("dot", "Old", "two", 1), ("dot", "Legacy", None, None),
            ("claude", "Other", "one", 1), ("dot", "Reconnected", "stale", 2),
            ("dot", "Ambiguous", "one", 1), ("dot", "Ambiguous", "two", 2),
        ]):
            db.add(RoomTaskRow(room="main", task_id=f"test-{n}", created_by="dot",
                               holder_instance=instance, holder_session=session, holder_epoch=epoch,
                               last_progress_at=now - timedelta(minutes=n),
                               lease_holder=agent, lease_until=now + timedelta(minutes=2)))
        await db.commit()
    report = await overview()
    assert len(report.executors) == 6
    for worker in report.executors:
        expected = ("Codex", "Laptop") if worker.session == "Local" else (None, None)
        assert (worker.runtime, worker.machine) == expected
    local = next(w for w in report.executors if w.session == "Local")
    assert [t.last_progress_at for t in local.tasks] == [now, now - timedelta(minutes=1)]
    assert "private_" not in report.model_dump_json()
