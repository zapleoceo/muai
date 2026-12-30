"""PostgreSQL: the queries behind the finance question of a business project. Synthetic data only."""
from __future__ import annotations

from datetime import UTC, date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from dashboard.console.department import roles
from dashboard.console.finance import scope
from dashboard.console.financier import deps, engine_role, event_queue, event_review
from dashboard.console.financier.gate import EVENT
from dashboard.console.financier.tools import Ctx
from dashboard.console.inbox import finance_reports
from dashboard.console.studio_team import state as st
from test_inbox_one_triage_pg import _event, one_triage  # noqa: F401 — фикстура схемы
from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_money import EventMoneyRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import jobs
from vera_shared.inbox.clarification import KIND as QUESTION
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
REFS = {"mono:mine"}
CTX = Ctx(REFS, date.today())
TABLES = ("fin_tx_links", "fin_transactions", "fin_accounts", "fin_sync_state")
LEDGER = """
CREATE TABLE fin_accounts (id bigint PRIMARY KEY, name text, provider_ref text);
CREATE TABLE fin_transactions (id bigint PRIMARY KEY, account_id bigint, op_type varchar(32), at timestamptz, day date,
  amount numeric(38, 8), currency varchar(16), counterparty_raw text, description text);
CREATE TABLE fin_tx_links (tx_id bigint, event_id bigint, kind text, confidence real, decided_by text,
  PRIMARY KEY (tx_id, event_id));
CREATE TABLE fin_sync_state (source text, scope text, endpoint text, cursor_ms bigint);
INSERT INTO fin_accounts VALUES (1, 'Mine', 'mono:mine');
"""
META = {"chat_id": -1000000000903, "chat_type": "channel", "chat_kind": "group", "media_kind": "photo", "msg_id": 7,
        "media_recognition": "ok_broker", "sender_id": 7000000001, "author_role": "counterparty", "direction": "received"}
SHOP = "[photo]\n--- recognized photo ---\nЧек магазина, итого 50"
STRANGER = 7000000002  # not listed for the project, so the careful path decides
BILL = "[photo]\n--- recognized photo ---\nГостевой счёт. Стол 5, итого 50"
ASK = AsyncMock(return_value=('{"decision":"clarify","reason":"Какую сумму учесть?"}', {}))


@pytest_asyncio.fixture
async def ledger(one_triage, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TOKEN_SECRET", "x" * 64)
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value=REFS))
    drop = f"DROP TABLE IF EXISTS {', '.join(TABLES)} CASCADE"  # another file may leave the real tables behind
    await one_triage.execute(drop + ";" + LEDGER)
    now = int(utc_naive_now().replace(tzinfo=UTC).timestamp())
    await st.put("finance_mono", "self", {"since": now - 30 * 86400, "accounts": {
        "mine": {"active": True, "cursor": now - 31 * 86400, "recent": now}}})
    try:
        yield one_triage
    finally:
        await one_triage.execute(drop)


class _Handed:
    """Stands for `gate.Engine`: the pass only hands the event over, the engine itself does not run here."""

    async def put(self, *_):
        return None


async def review_events(ask, limit=1):
    """The pass over the events, then the answer of the model `ask` to those it handed to the engine role."""
    waiting: set[int] = set()
    handled, failed = await event_review.review_events(CTX, _Handed(), limit, waiting)
    for ident in sorted(waiting):
        row = {"kind": EVENT, "data": {"payload": {"event_id": ident, "backlog": False}}}
        step = await engine_role._prepare_event(row, CTX)
        if isinstance(step, roles.Request):
            text, _ = await ask(step.messages)
            step = await engine_role._apply_event({**row, "memo": step.memo}, text)
        if not isinstance(step, roles.Done):
            failed += 1
            continue
        if step.effect:
            await step.effect()
        handled += 1
    return handled, failed


async def bind():
    async with get_session() as db:
        db.add(ProjectMembershipRow(project="veranda", kind="chat", key="903", source="test"))
        db.add(ProjectMembershipRow(project="veranda", kind="person", key="7000000001", source="test"))


async def handed(content=SHOP, signals=(), key="report", **meta):
    ident = await _event(key, content_text=content, metadata_={**META, **meta}, project="veranda",
                         triage_status="done",
                         triage_metadata={"needs_action": True, "signals": [{"type": kind} for kind in signals]})
    async with get_session() as db:
        db.add(EventMoneyRow(event_id=ident, amount=Decimal(50), currency="USD", origin="media",
                             occurred_at=utc_naive_now(), excerpt="synthetic"))
    await st.put(jobs.INPUT, str(ident), {"state": "decided"})
    await st.put(repo.RECEIPT, str(ident), {"decision": "memory", "reaction": "finance", "project": "veranda",
                                            "dispatcher_reaction": "to_finance", "reason": "synthetic"})
    return ident


async def posting(conn, ident=None):
    await conn.execute("INSERT INTO fin_transactions VALUES (1, 1, 'statement', $1, $2, -50, 'USD', 'shop', NULL)",
                       utc_naive_now().replace(tzinfo=UTC), date.today())
    if ident:
        await conn.execute("INSERT INTO fin_tx_links VALUES (1, $1, 'receipt', 1, 'owner')", ident)


async def test_no_operation_then_a_late_posting(ledger):
    await bind()
    ident = await handed()
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(event_queue.KIND, str(ident)))["decision"] == event_queue.NO_OPERATION
    assert not await st.find(QUESTION, str(ident))
    assert (await event_queue.progress())["no_operation"] == 1
    near = await deps.money_near(Decimal(-50), "USD", utc_naive_now())
    assert [found["event_id"] for found in near] == [ident]
    await posting(ledger, ident)
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(ident)))["status"] == "open"


async def test_candidate_posting_keeps_the_question(ledger):
    await bind()
    ident = await handed(sender_id=STRANGER)
    await posting(ledger)
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(ident)))["status"] == "open"


@pytest.mark.parametrize("behind,extracted,open_", [
    (0, True, False), (3, True, True), (None, True, True), (None, False, False)])
async def test_history_of_the_exchange_has_to_be_read(ledger, monkeypatch, behind, extracted, open_):
    monkeypatch.setattr(scope, "confirmed_refs", AsyncMock(return_value={"bybit:key"}))
    now = utc_naive_now().replace(tzinfo=UTC)
    if behind is not None:
        for name in ("deposit", "withdrawal"):
            await ledger.execute("INSERT INTO fin_sync_state VALUES ('bybit', 'key', $1, $2)", name,
                                 int((now - timedelta(days=behind)).timestamp() * 1000))
    for day in (now - timedelta(days=3), now):
        await st.put("finance_bybit", f"key/{day.astimezone(st.TZ):%Y-%m}", {"items": {}, "at": st.clock()})
    await bind()
    ident = await handed(BILL + ", проверьте заказ", sender_id=STRANGER)
    if not extracted:
        await ledger.execute("DELETE FROM event_money WHERE event_id = $1", ident)
    assert await review_events(ASK, 1) == (1, 0)
    assert bool(await st.find(QUESTION, str(ident))) is open_


@pytest.mark.parametrize("message", [7, "7"])
async def test_owner_reply_keeps_the_question(ledger, message):
    await bind()
    ident = await handed()
    await _event("reply", triage_status="done", occurred_at=utc_naive_now() + timedelta(minutes=1),
                 metadata_={"chat_id": META["chat_id"], "direction": "sent", "reply_to_msg_id": message})
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(ident)))["status"] == "open"


async def test_hidden_task_gets_a_card_and_a_late_statement_reviews_it(ledger):
    await bind()
    ident = await handed(signals=("task",), sender_id=STRANGER)
    assert await review_events(ASK, 1) == (1, 0)
    assert not await st.find(QUESTION, str(ident))
    assert await ledger.fetchval("SELECT project FROM room_tasks WHERE task_id = $1", f"vera-inbox-{ident}") == "Veranda"
    assert await review_events(ASK, 1) == (0, 0)
    await posting(ledger)  # not linked by anybody
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(ident)))["status"] == "open"
    assert await review_events(ASK, 1) == (0, 0)


@pytest.mark.parametrize("sender", [META["sender_id"], STRANGER])
async def test_sweep_closes_an_old_question(ledger, sender):
    ident = await handed(sender_id=sender)
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(ident)))["status"] == "open"
    await bind()
    await finance_reports.close_reports()
    question = await st.find(QUESTION, str(ident))
    assert (question["status"], question["closed_by"]) == ("resolved", event_queue.NO_OPERATION) and "answer" not in question


async def test_a_staff_message_is_settled_by_code_until_a_posting_matches(ledger):
    await bind()
    ident = await handed(signals=("task",))
    silent = AsyncMock()
    assert await review_events(silent, 1) == (1, 0)
    silent.assert_not_awaited()
    assert not await ledger.fetchval("SELECT count(*) FROM room_tasks WHERE task_id = $1", f"vera-inbox-{ident}")
    await posting(ledger)
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(ident)))["status"] == "open"


async def test_sweep_turns_a_staff_request_into_one_card(ledger):
    ident = await handed("[photo] нужно решение" + SHOP.removeprefix("[photo]"))
    assert await review_events(ASK, 1) == (1, 0)
    await bind()
    await finance_reports.close_reports()
    assert (await st.find(QUESTION, str(ident)))["closed_by"] == event_queue.NO_OPERATION
    assert (await st.find(event_queue.KIND, str(ident)))["card"] == f"vera-inbox-{ident}"
    assert await ledger.fetchval("SELECT count(*) FROM room_tasks WHERE task_id = $1", f"vera-inbox-{ident}") == 1


async def test_proof_on_the_photo_and_a_late_match_by_name(ledger):
    await ledger.execute("UPDATE fin_accounts SET name = 'mono · Мои · 1234 · abcdef'")
    await bind()
    card = await handed(SHOP + ", карта **** 1234")
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(card)))["status"] == "open"
    shop = await handed(SHOP + ", Synthetic Store", key="shop", msg_id=9)
    await ledger.execute("DELETE FROM event_money WHERE event_id = $1", shop)
    assert await review_events(ASK, 1) == (1, 0)
    assert not await st.find(QUESTION, str(shop))
    await posting(ledger)
    await ledger.execute("UPDATE fin_transactions SET counterparty_raw = 'Synthetic Store'")
    assert await review_events(ASK, 1) == (1, 0)
    assert (await st.find(QUESTION, str(shop)))["status"] == "open"
