"""A manual dry run: real reads and model turns, no write operation is executed."""
from __future__ import annotations

import json

import pytest
import pytest_asyncio
from dashboard.console import studio_broker
from dashboard.console.department import api, documents, store, worker
from fastapi import HTTPException
from studio_kit import FakeBroker, install_staff, patch_broker

pytestmark = pytest.mark.asyncio
AGENT = "staff-atlas"


@pytest_asyncio.fixture
async def broker(sqlite_db, monkeypatch):
    await install_staff()
    fake = FakeBroker()
    patch_broker(monkeypatch, fake)
    save = {"tool": "knowledge.save", "args": {"id": "notes", "title": "Заметки", "text": "Черновик", "rev": 1}}
    replies = iter([{"actions": [{"tool": "knowledge.read", "args": {"id": "notes"}}, save]}, {"answer": "Готово"}])
    answers = {}

    async def result(job, *, cancel=False):
        if job not in answers:
            answers[job] = next(replies)
        return {"agent": AGENT, "status": "done", "text": json.dumps(answers[job], ensure_ascii=False)}
    monkeypatch.setattr(studio_broker, "job_detail", result)
    await documents.save("notes", documents.Edit(title="Заметки", text="Очередь пуста", rev=0))
    await api.save_grants(AGENT, api.Grants(rev=0, tools=["knowledge.read", "knowledge.save"], documents=["notes"]))
    return fake


def _order(**extra) -> api.Manual:
    return api.Manual(agent=AGENT, version=1, prompt="Проверь", priority="batch", request_id="probe", **extra)


async def _drive() -> dict:
    for _ in range(8):
        await worker.tick(schedule=False)
    return (await store.rows())[0]


async def test_dry_run_reads_but_does_not_write(broker):
    await api.manual(_order(dry_run=True))
    row = await _drive()

    assert row["state"] == "done" and row["dry_run"] is True
    read, write = row["actions"]
    assert read["result"]["text"] == "Очередь пуста"
    assert write["result"] == {"dry_run": True, "executed": False}
    assert write["args"]["text"] == "Черновик"
    assert (await documents.context(["notes"]))[0]["text"] == "Очередь пуста"
    assert all(call[0]["no_shell"] for call in broker.calls)


async def test_usual_manual_run_still_writes(broker):
    await api.manual(_order())
    row = await _drive()

    assert row["state"] == "done" and "dry_run" not in row
    assert (await documents.context(["notes"]))[0]["text"] == "Черновик"


@pytest.mark.parametrize("first", [True, False])
async def test_request_number_keeps_its_mode(broker, first):
    await api.manual(_order(dry_run=first))

    with pytest.raises(HTTPException) as error:
        await api.manual(_order(dry_run=not first))
    assert error.value.status_code == 409
