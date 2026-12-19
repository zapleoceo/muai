"""F4: FinanceSource кладёт новые операции Bybit/Mono во Входящие — идемпотентно, только личные счета, с откатом."""
import logging
from datetime import timedelta

import pytest
from dashboard.console.inbox import finance_rows, finance_worker
from sqlalchemy import text
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import finance_intake
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.inbox.finance_source import FinanceSource, enabled, summary
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

DDL = (
    "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, source TEXT, name TEXT, owner TEXT)",
    "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, op_type TEXT, at TIMESTAMP,"
    " amount NUMERIC, currency TEXT, description TEXT)",
)
SECRET_AMOUNT = "4817.55"


async def _seed(db, rows):
    async with db() as s:
        for ddl in DDL:
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Моя карта','self'),(2,'mono','Карта мамы','mother'),"
                             "(3,'bybit','Bybit',NULL),(4,'manual','Наличные','self')"))
        for n, account, op, age, amount in rows:
            await s.execute(text("INSERT INTO fin_transactions VALUES (:n,:a,:op,:at,:amount,'UAH','Кофе')"),
                            {"n": n, "a": account, "op": op, "at": utc_naive_now() - age, "amount": amount})
        await s.commit()


async def _counts(db):
    async with db() as s:
        return [await s.scalar(text(q)) for q in ("SELECT count(*) FROM fin_transactions",
                                                  "SELECT count(*) FROM inbox_items WHERE source_kind='transaction'")]


HOUR = timedelta(hours=1)
ROWS = [(1, 1, "statement", HOUR, "-120.50"), (2, 2, "statement", HOUR, "-999"), (3, 3, "card", HOUR, "-5"),
        (4, 3, "execution", HOUR, "-7"), (5, 4, "statement", HOUR, "-1"), (6, 1, "statement", timedelta(days=30), "-8"),
        (7, 3, "deposit", HOUR, "100")]


async def test_only_personal_money_postings(sqlite_db):
    await _seed(sqlite_db, ROWS)
    found = await FinanceSource().pull(0)
    assert [c.source_ref for c in found] == ["1", "3", "7"]  # не мать, не журнал биржи, не ручной счёт, не история
    assert {(c.source, c.kind, c.tx_id) for c in found} == {("mono", "transaction", 1), ("bybit", "transaction", 3), ("bybit", "transaction", 7)}
    assert found[0].summary == "Mono · −120.5 UAH · Кофе"


async def test_idempotent_never_twice_and_finance_untouched(sqlite_db):
    await _seed(sqlite_db, ROWS)
    before = (await _counts(sqlite_db))[0]
    assert await finance_intake.run_once() == 3
    assert await finance_intake.run_once() == 0  # курсор ушёл вперёд
    await inbox_repo.admit(InboxCandidate(source_kind="transaction", source_ref="1", cursor=1, tx_id=1))  # прямой повтор
    assert await _counts(sqlite_db) == [before, 3]


async def test_repeat_keeps_dispatcher_decision(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once()
    item = await inbox_repo.get("transaction", "1")
    async with sqlite_db() as s:
        row = await s.get(InboxItemRow, item.id)
        row.reaction, row.status = "to_finance", "decided"
        await s.commit()
    await inbox_repo.admit(InboxCandidate(source_kind="transaction", source_ref="1", cursor=1, tx_id=1, summary="другое"))
    again = await inbox_repo.get("transaction", "1")
    assert (again.reaction, again.status, again.summary) == ("to_finance", "decided", item.summary)


async def test_rollback_removes_only_transactions(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once()
    await inbox_repo.admit(InboxCandidate(source_kind="event", source_ref="42", cursor=42))
    before = (await _counts(sqlite_db))[0]
    assert await finance_intake.rollback() == 3
    assert await _counts(sqlite_db) == [before, 0]
    assert await inbox_repo.get("event", "42") is not None


async def test_no_amounts_in_logs(sqlite_db, caplog, monkeypatch):
    await _seed(sqlite_db, [(1, 1, "statement", HOUR, "-" + SECRET_AMOUNT)])
    monkeypatch.setenv("FINANCE_INBOX", "on")
    with caplog.at_level(logging.DEBUG):
        await finance_worker.tick()
    # Драйвер SQLite пишет параметры запросов на DEBUG только в тесте; смотрим журнал самой части F4.
    own = " ".join(r.getMessage() for r in caplog.records if r.name.startswith(("vera_shared.inbox", "dashboard")))
    assert "admitted 1" in own and SECRET_AMOUNT not in own and "Моя карта" not in own


async def test_feed_row_has_transaction_action_and_flag(sqlite_db, monkeypatch):
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once()
    monkeypatch.setenv("FINANCE_INBOX", "off")
    assert await finance_rows.rows("", "", "") == []
    monkeypatch.setenv("FINANCE_INBOX", "on")
    rows = await finance_rows.rows("", "", "")
    assert len(rows) == 3 and all(r["mark"]["tx_id"] and r["id"].startswith("tx:") for r in rows)
    assert [r["source"] for r in await finance_rows.rows("mono", "", "")] == ["mono"]
    assert await finance_rows.rows("telegram", "", "") == []


async def test_flag_validation_and_off_tick(sqlite_db, monkeypatch):
    monkeypatch.delenv("FINANCE_INBOX", raising=False)
    assert enabled() is False and await finance_worker.tick() == 0
    monkeypatch.setenv("FINANCE_INBOX", "both")
    with pytest.raises(ValueError, match="FINANCE_INBOX"):
        enabled()


def test_summary_sign():
    from decimal import Decimal
    assert summary("bybit", Decimal("100.00"), "USD", None) == "Bybit · +100 USD"
