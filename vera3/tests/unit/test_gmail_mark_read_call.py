"""The admission rule and the call made after a saved decision."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from dashboard.console.inbox import mark_read as caller
from dashboard.console.inbox import rapid, repo, worker
from dashboard.console.inbox.mark_read_gate import may_mark_read
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import SECRET, WORK, Gmail, letter, seed_letter, wire
from test_inbox_recovery import lease
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("INTERNAL_SECRET", SECRET)
    monkeypatch.setenv("INBOX_TRIAGE", "one")
    # SQLite has no trigger of migration 091, so the decision stays in KV here.
    monkeypatch.setenv("INBOX_STORE", "kv")


async def test_quiet_newsletter_is_admitted():
    assert may_mark_read(*letter())
    assert may_mark_read(*letter(receipt__decision="memory", receipt__reaction="ask",
                                 receipt__dispatcher_reaction="no_action"))


@pytest.mark.parametrize("changes", [
    {"meta__bulk": []},  # personal letter
    {"meta__bulk": True},
    {"meta__bulk": "list-unsubscribe"},
    {"meta__bulk": ["something-else"]},
    {"meta__attachment_names": ["a.pdf"]},
    {"meta__direction": "sent"},
    {"source": "telegram"},
    {"account": WORK},
    {"content": "Your invoice 123 is ready"},
    {"content": "Special price $19"},
    {"content": "Оплата по тарифу"},
    {"meta__subject": "New sign-in to your account"},
    {"content": "Your verification code"},
    {"meta__subject": "New vacancy for you"},
    {"content": "Договор действует до 12.01"},
    {"content": "Can you reply?"},
    {"triage__topics": ["финансы"]},
    {"triage__needs_action": True},
    {"triage__needs_action": None},
    {"triage__signals": [{"type": "task"}]},
    {"triage__signals": [{"type": "offer"}]},
    {"triage__signals": [{"type": "event"}]},
    {"triage__signals": [{"type": "decision"}]},
    {"triage__signals": [{}]},
    {"triage__signals": [{"type": "anomaly"}]},
    {"triage__signals": [{"type": "question"}]},
    {"triage__signals": [{"type": "security_alert"}]},
    {"triage__signals": [{"type": "news", "date": "2027-01-01"}]},
    {"triage__signals": None},
    {"triage__topics": None},
    {"triage": None},
    {"meta": None},
    {"content": ""},
    {"status": "pending"},
    {"importance": None},
    {"importance": -1},
    {"importance": True},
    {"importance": "10"},
    {"importance": 50},
    {"receipt__importance": 70},
    {"receipt__importance": None},
    {"receipt__decision": "pending"},
    {"receipt__decision": "action"},
    {"receipt__task_id": "card"},
    {"receipt__question": "?"},
    {"receipt__review": True},
    {"receipt__fallback": "TimeoutError"},
    {"receipt__reaction": "verify_after_triage"},
    {"receipt__reaction": "finance"},
    {"receipt__dispatcher_reaction": "needs_owner"},
    {"receipt__dispatcher_reaction": "reply_needed"},
    {"receipt__security": {"system": "x"}},
])
async def test_doubt_keeps_the_letter_unread(changes):
    assert not may_mark_read(*letter(**changes))


async def test_missing_receipt():
    assert not may_mark_read(letter()[0], None)


async def decide_and_wait():
    agent = AsyncMock(return_value={"route": "noise", "importance": 10})
    await rapid.process_event(await lease(1), agent=agent)
    for task in list(caller._running):
        await task


def spy(monkeypatch, transport):
    calls = []

    def client():
        calls.append(1)
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(caller, "_client", client)
    return calls


@pytest.mark.parametrize("mode,writes", [("off", 0), ("dry_run", 0), ("on", 1)])
async def test_call_follows_the_saved_decision(sqlite_db, monkeypatch, mode, writes):
    google = Gmail()
    calls = spy(monkeypatch, await wire(monkeypatch, google, mode))
    await seed_letter(sqlite_db)
    await decide_and_wait()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "noise"
    assert len(calls) == (mode != "off") and len(google.writes) == writes
    assert bool(google.requests) == (mode != "off")


@pytest.mark.parametrize("mode", ["dry_run", "on"])
async def test_legacy_triage_never_calls(sqlite_db, monkeypatch, mode):
    google = Gmail()
    calls = spy(monkeypatch, await wire(monkeypatch, google, mode))
    monkeypatch.setenv("INBOX_TRIAGE", "legacy")
    await seed_letter(sqlite_db)
    await decide_and_wait()
    await worker.tick()
    assert not caller._running and not calls and not google.requests


async def test_old_and_repeated_inputs_are_not_marked(monkeypatch):
    monkeypatch.setenv("GMAIL_MARK_READ", "on")
    now = utc_naive_now()
    row = {"id": 1, "source": "gmail", "at": now, "received_at": now}
    assert caller.after_decision({}, {**row, "at": now - timedelta(days=1)}) is None
    for key in ("tail", "manual_retry", "clarification", "revisit"):
        assert caller.after_decision({key: True}, row) is None


async def test_failed_call_keeps_the_decision(sqlite_db, monkeypatch):
    monkeypatch.setenv("GMAIL_MARK_READ", "on")

    def broken(request):
        raise httpx.ConnectError("synthetic")

    spy(monkeypatch, httpx.MockTransport(broken))
    await seed_letter(sqlite_db)
    await decide_and_wait()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "noise"


@pytest.mark.parametrize("final,writes", [("done", 1), ("processing", 0), ("error", 0)])
async def test_letter_decided_before_triage_waits_for_it(sqlite_db, monkeypatch, final, writes):
    google = Gmail()
    spy(monkeypatch, await wire(monkeypatch, google, "on"))
    monkeypatch.setattr(caller, "TRIAGE_WAITS", (0, 0, 0))
    await seed_letter(sqlite_db, status="pending")
    reads = []
    events = repo.events

    async def triage_ends_between_reads(**kwargs):
        rows = await events(**kwargs)
        if kwargs.get("detail") and caller._running:
            reads.append(rows[0]["status"])
            async with get_session() as db:
                (await db.get(EventRow, 1)).triage_status = final
        return rows

    monkeypatch.setattr(repo, "events", triage_ends_between_reads)
    await decide_and_wait()
    assert reads[:2] == ["pending", final] and len(google.writes) == writes


async def test_every_service_of_the_path_gets_the_switch():
    compose = yaml.safe_load((Path(__file__).parents[2] / "infra/docker-compose.yml").read_text())
    for service in ("ingestor-gmail", "dashboard", "dispatcher"):
        environment = compose["services"][service]["environment"]
        assert environment["GMAIL_MARK_READ"] == "${GMAIL_MARK_READ:-off}"
        assert "INTERNAL_SECRET" in environment
