"""I1: экран читает то же из inbox_items (INBOX_STORE=tables), что из KV; репозиторий и порт источников."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import feed, repo, store
from test_inbox_dispatch import add, event
from vera_shared.db.models_console import ConsoleStudioItemRow as Kv
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.inbox.sources import EventsSource
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

RECEIPTS = {
    1: {"decision": "noise", "reason": "Рассылка", "task_id": None},
    2: {"decision": "pending", "reason": "Передано профильному обработчику", "task_id": None},
    3: {"decision": "memory", "reason": "Без поручения", "task_id": None, "review": True},
}


async def _seed(db) -> None:
    rows = [event(n) for n in range(1, 6)]
    for n, body in RECEIPTS.items():
        rows.append(Kv(kind="inbox_receipt", id=str(n), body={**body, "id": str(n)}))
        # В PostgreSQL копию пишет триггер 091; в SQLite кладём её так же, как он.
        rows.append(InboxItemRow(source_kind="event", source_ref=str(n), status="decided",
                                 kv_receipt={**body, "id": str(n)}, steps=[]))
    rows.append(Kv(kind="inbox_job", id="4", body={"id": "4", "state": "specialist", "at": "x"}))
    rows.append(InboxItemRow(source_kind="event", source_ref="4", status="deciding",
                             job_state="specialist", kv_job={"id": "4", "state": "specialist"}, steps=[]))
    studio = {"decision": "action", "task_id": "studio-x", "reason": "Прямое поручение", "id": "studio-x"}
    rows.append(Kv(kind="inbox_receipt", id="studio-x", body=studio))
    rows.append(InboxItemRow(source_kind="system", source_ref="studio-x", status="decided",
                             kv_receipt=studio, steps=[]))
    await add(db, *rows)


def _strip(page: dict) -> dict:
    return {k: v for k, v in page.items() if k != "sources"}


async def test_screen_same_in_both_modes(sqlite_db, monkeypatch):
    await _seed(sqlite_db)
    answers = {}
    for mode in store.MODES:
        monkeypatch.setenv("INBOX_STORE", mode)
        answers[mode] = (
            _strip(await feed.inbox("", "", "", "")),
            _strip(await feed.inbox("", "pending", "", "")),
            await repo.events(dispatch=True),
            await repo.direct_decisions(),
        )
    assert answers["kv"] == answers["tables"]
    page = answers["tables"][0]
    decisions = {m["id"]: m["decision"] for m in page["items"]}
    assert decisions["1"] == "noise" and decisions["2"] == "pending"
    assert answers["tables"][3] == {"studio-x": "Прямое поручение"}


async def test_unknown_mode_is_rejected(monkeypatch):
    monkeypatch.setenv("INBOX_STORE", "both")
    with pytest.raises(ValueError, match="INBOX_STORE"):
        store.mode()


async def test_repository_contract(sqlite_db):
    now = utc_naive_now()
    await add(sqlite_db, event(10, meta={"chat_id": 77}), event(11, status="hidden"),
              event(12, source="gmail", at=now - timedelta(days=1)))
    source = EventsSource(("telegram", "gmail"))
    found = await source.pull(0)
    assert [c.source_ref for c in found] == ["10", "12"]
    assert found[0].thread_key == "telegram::chat_id:77"
    assert await source.pull(found[-1].cursor) == []

    first = await inbox_repo.admit(found[0])
    assert await inbox_repo.admit(found[0]) == first
    await inbox_repo.add_step(first, "rules", "done", 12)
    await inbox_repo.add_step(first, "model", "running")
    item = await inbox_repo.get("event", "10")
    assert item and item.status == "new" and [s["step"] for s in item.steps] == ["rules", "model"]
    assert await inbox_repo.add_attempt(first, queue="agent.server-dispatcher", step=1, provider="p",
                                        model="m", ms=900, outcome="timeout", error_kind="deadline") == 1
    assert await inbox_repo.add_attempt(first, queue="agent.server-dispatcher", step=2, provider="q",
                                        model="m2", ms=700, outcome="ok") == 2
    assert [a["outcome"] for a in await inbox_repo.attempts(first)] == ["timeout", "ok"]
    assert [i.source_ref for i in await inbox_repo.recent(statuses=("new",))] == ["10"]
    with pytest.raises(LookupError):
        await inbox_repo.add_step(10**9, "rules", "done")
    await inbox_repo.admit(InboxCandidate(source_kind="system", source_ref="ci:1", cursor=0))
    assert await inbox_repo.recent(changed_after=now + timedelta(hours=1)) == []


async def test_parity_counts(sqlite_db):
    await _seed(sqlite_db)
    assert await inbox_repo.parity() == {
        "inbox_receipt": {"kv": 4, "tables": 4, "matched": 4},
        "inbox_job": {"kv": 1, "tables": 1, "matched": 1},
    }
