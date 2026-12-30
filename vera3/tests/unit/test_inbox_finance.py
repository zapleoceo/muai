"""F4: FinanceSource кладёт новые операции Bybit/Mono во Входящие — идемпотентно, только личные счета, с откатом."""
import hashlib
import json
import logging
from datetime import timedelta

import pytest
from dashboard.console.finance import bybit, scope
from dashboard.console.inbox import feed, finance_rows, finance_worker, live_feed
from sqlalchemy import text
from test_inbox_dispatch import add, event
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import finance_intake
from vera_shared.inbox import repo as inbox_repo
from vera_shared.inbox.contracts import InboxCandidate
from vera_shared.inbox.finance_source import FinanceSource, enabled, summary
from vera_shared.inbox.routing import TRANSACTION_RULE
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def without_the_financier(monkeypatch):
    """Финансист включён по умолчанию и читает свои таблицы; здесь проверяется лента без него."""
    monkeypatch.setenv("FINANCIER", "off")


DDL = (
    "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, source TEXT, name TEXT, provider_ref TEXT)",
    "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, op_type TEXT, at TIMESTAMP,"
    " amount NUMERIC, currency TEXT, description TEXT, status TEXT, explanation TEXT, explained_by TEXT,"
    " confidence REAL, explained_at TIMESTAMP)",
)
SECRET_AMOUNT = "4817.55"


async def _seed(db, rows):
    async with db() as s:
        for ddl in DDL:
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Моя карта','mono:k1'),(2,'mono','Карта мамы','mono:k2'),"
                             "(3,'bybit','Bybit','bybit:S'),(4,'manual','Наличные',NULL),"
                             "(5,'mono','Карта без документа','mono:k9'),(6,'bybit','Bybit','bybit:OLD')"))
        s.add_all([Doc(kind="finance_mono", id="self", body={"accounts": {"k1": {}}}),
                   Doc(kind="finance_mono", id="mother", body={"accounts": {"k2": {}}})])
        for n, account, op, age, amount in rows:
            await s.execute(text("INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, description) VALUES (:n,:a,:op,:at,:amount,'UAH','Кофе')"),
                            {"n": n, "a": account, "op": op, "at": utc_naive_now() - age, "amount": amount})
        await s.commit()


async def _counts(db):
    async with db() as s:
        return [await s.scalar(text(q)) for q in ("SELECT count(*) FROM fin_transactions",
                                                  "SELECT count(*) FROM inbox_items WHERE source_kind='transaction'")]


HOUR = timedelta(hours=1)
SOURCE = FinanceSource(scope.confirmed_refs)


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setattr(bybit, "account_scope", lambda: "S")
ROWS = [(1, 1, "statement", HOUR, "-120.50"), (2, 2, "statement", HOUR, "-999"), (3, 3, "card", HOUR, "-5"),
        (4, 3, "execution", HOUR, "-7"), (5, 4, "statement", HOUR, "-1"), (6, 1, "statement", timedelta(days=30), "-8"),
        (7, 3, "deposit", HOUR, "100"),
        (8, 5, "statement", HOUR, "-2"), (9, 6, "statement", HOUR, "-3")]


async def test_only_personal_money_postings(sqlite_db):
    await _seed(sqlite_db, ROWS)
    found = await SOURCE.pull(0)
    assert [c.source_ref for c in found] == ["1", "3", "7"]  # не мать, не NULL и не другой владелец Mono, не журнал биржи, не ручной счёт, не история
    assert {(c.source, c.kind, c.tx_id) for c in found} == {("mono", "transaction", 1), ("bybit", "transaction", 3), ("bybit", "transaction", 7)}
    assert all(c.summary is None and c.account is None for c in found)  # в inbox_items только ссылка


async def test_idempotent_never_twice_and_finance_untouched(sqlite_db):
    await _seed(sqlite_db, ROWS)
    before = (await _counts(sqlite_db))[0]
    assert await finance_intake.run_once(SOURCE) == 3
    item = await inbox_repo.get("transaction", "1")
    assert item.status == "decided" and item.reaction == TRANSACTION_RULE.reaction
    assert item.decided_by == "rule:transaction" and item.sla_state == "in_time"
    assert item.decided_at and item.task_id is None and item.summary is None
    assert [(step["step"], step["state"]) for step in item.steps] == [("dispatch", "done")]
    assert await finance_intake.run_once(SOURCE) == 0
    await inbox_repo.admit(InboxCandidate(source_kind="transaction", source_ref="1", cursor=1, tx_id=1))  # прямой повтор
    assert await inbox_repo.get("transaction", "1") == item
    assert await _counts(sqlite_db) == [before, 3]


async def test_finance_intake_accepts_a_late_committing_operation_below_existing_ids(sqlite_db):
    await _seed(sqlite_db, [(3, 3, "card", HOUR, "-5")])
    assert await finance_intake.run_once(SOURCE) == 1
    async with sqlite_db() as s:
        await s.execute(text(
            "INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, description) VALUES (1, 1, 'statement', :at, -10, 'UAH', 'fixture')"),
            {"at": utc_naive_now() - HOUR})
        await s.commit()
    assert await finance_intake.run_once(SOURCE, limit=1) == 1
    assert (await inbox_repo.get("transaction", "1")).reaction == "to_finance"
    assert await finance_intake.run_once(SOURCE) == 0


async def test_repeat_keeps_dispatcher_decision(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once(SOURCE)
    item = await inbox_repo.get("transaction", "1")
    async with sqlite_db() as s:
        row = await s.get(InboxItemRow, item.id)
        row.reaction, row.status = "expected", "closed"
        await s.commit()
    await inbox_repo.admit(InboxCandidate(source_kind="transaction", source_ref="1", cursor=1, tx_id=1, summary="другое"),
                           initial_rule=TRANSACTION_RULE)
    again = await inbox_repo.get("transaction", "1")
    assert (again.reaction, again.status, again.summary) == ("expected", "closed", item.summary)


async def test_flagged_intake_recovers_older_pending_in_place_but_only_for_current_account(sqlite_db, monkeypatch):
    await _seed(sqlite_db, ROWS)
    received = utc_naive_now() - HOUR

    async def legacy(tx_id):
        return await inbox_repo.admit(InboxCandidate(source_kind="transaction", source_ref=str(tx_id),
                                                     cursor=tx_id, tx_id=tx_id, source="mono", received_at=received))

    personal_id, revoked_id = await legacy(1), await legacy(2)
    monkeypatch.setenv("FINANCIER", "off")
    monkeypatch.setenv("FINANCE_INBOX", "off")
    assert await finance_worker.tick() == 0
    assert (await inbox_repo.get("transaction", "1")).status == "new"
    assert await finance_rows.rows("finance", "", "") == []

    monkeypatch.setenv("FINANCE_INBOX", "on")
    assert await finance_worker.tick() == 3
    item = await inbox_repo.get("transaction", "1")
    revoked = await inbox_repo.get("transaction", "2")
    assert (item.id, item.received_at, item.reaction, item.sla_state) == (personal_id, received, "to_finance", "late")
    assert (revoked.id, revoked.status, revoked.reaction) == (revoked_id, "new", None)
    page = await finance_rows.rows("finance", "", "")
    assert {i["mark"]["tx_id"] for i in page} == {1, 3, 7}
    assert all(i["reason"] == "Передано в очередь Финансиста" and i["task"] is None and not i["can_create"] for i in page)
    assert await finance_worker.tick() == 0
    assert await inbox_repo.get("transaction", "1") == item


async def test_rollback_removes_only_transactions(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once(SOURCE)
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
    await finance_intake.run_once(SOURCE)
    monkeypatch.setenv("FINANCE_INBOX", "off")
    assert await finance_rows.rows("", "", "") == []
    monkeypatch.setenv("FINANCE_INBOX", "on")
    rows = await finance_rows.rows("", "", "")
    assert len(rows) == 3 and all(r["mark"]["tx_id"] and r["id"].startswith("tx:") for r in rows)
    assert await finance_rows.rows("telegram", "", "") == []
    monkeypatch.setenv("FINANCE_INBOX", "both")  # неверное значение действует как значение по умолчанию: on
    assert await finance_rows.rows("", "", "") == rows


async def test_finance_result_current_visible_and_optional(sqlite_db, monkeypatch):
    await _seed(sqlite_db, ROWS[:1])
    for flag in ("FINANCE_INBOX", "FINANCE_EXPLAIN", "FINANCIER"):
        monkeypatch.setenv(flag, "on")
    await finance_worker.tick()
    item = await inbox_repo.get("transaction", "1")
    pending = "Передано в очередь Финансиста"
    async with sqlite_db() as s:
        await s.execute(text("CREATE TABLE financier_seen(subject TEXT, fingerprint TEXT, outcome TEXT)"))
        await s.execute(text("CREATE TABLE fin_explanations(tx_id INTEGER, status TEXT, explanation TEXT, "
                             "explained_by TEXT, rule TEXT, confidence REAL, linked_tx_id INTEGER, "
                             "edited_by_owner BOOLEAN, explained_at TIMESTAMP)"))
        await s.commit()
    assert (await finance_rows.rows("", "", ""))[0]["reason"] == pending
    fingerprint = hashlib.sha256(json.dumps([1, item.summary]).encode()).hexdigest()[:32]
    async with sqlite_db() as s:
        await s.execute(text("INSERT INTO financier_seen VALUES (:subject, :fp, 'done')"),
                        {"subject": f"inbox:{item.id}", "fp": fingerprint})
        await s.execute(text("INSERT INTO fin_explanations VALUES (1,'explained','Подписка','owner',NULL,1,NULL,true,NULL)"))
        await s.commit()
    result = "Финансист завершил разбор · Владелец — Подписка"
    assert (await finance_rows.rows("", "", "подписка"))[0]["reason"] == result
    assert (await live_feed.feed())["items"][0]["outcome"]["reason"] == result
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")  # записанное объяснение видно при любом значении переключателя
    async with sqlite_db() as s:
        await s.execute(text("UPDATE financier_seen SET outcome='error'"))
        await s.commit()
    assert (await finance_rows.rows("", "", ""))[0]["reason"] == "Финансист не завершил разбор · Владелец — Подписка"
    async with sqlite_db() as s:
        await s.execute(text("UPDATE financier_seen SET fingerprint='old'"))
        await s.commit()
    assert (await finance_rows.rows("", "", ""))[0]["reason"] == "Владелец — Подписка"
    async with sqlite_db() as s:
        await s.execute(text("UPDATE fin_accounts SET provider_ref='mono:other'"))
        await s.commit()
    assert await finance_rows.rows("", "", "") == []
    assert (await live_feed.feed())["items"] == []


async def test_flag_validation_and_off_tick(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_INBOX", "off")
    assert enabled() is False and await finance_worker.tick() == 0
    monkeypatch.delenv("FINANCE_INBOX")
    assert enabled() is True  # по умолчанию операции попадают во Входящие
    monkeypatch.setenv("FINANCE_INBOX", "both")
    assert enabled() is True  # неверное значение действует как значение по умолчанию


def test_summary_sign():
    from decimal import Decimal
    assert summary("bybit", Decimal("100.00"), "USD", None) == "Bybit · +100 USD"


async def test_row_disappears_on_real_revocation(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_INBOX", "on")
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once(SOURCE)
    assert sorted(r["mark"]["tx_id"] for r in await finance_rows.rows("", "", "")) == [1, 3, 7]
    async with sqlite_db() as s:  # владелец убрал счёт из документа self (Mono)
        await s.merge(Doc(kind="finance_mono", id="self", body={"accounts": {}}))
        await s.commit()
    assert sorted(r["mark"]["tx_id"] for r in await finance_rows.rows("", "", "")) == [3, 7]
    monkeypatch.setattr(bybit, "account_scope", lambda: "")  # ключ Bybit снят — нет и Bybit
    assert await finance_rows.rows("", "", "") == []
    monkeypatch.setattr(bybit, "account_scope", lambda: "S")
    assert len(await finance_rows.rows("", "", "")) == 2  # вернулся в контур — виден снова


async def test_old_bybit_key_and_unconfirmed_never_admitted(sqlite_db):
    await _seed(sqlite_db, ROWS)
    assert not {c.source_ref for c in await SOURCE.pull(0)} & {"2", "8", "9", "5"}  # мать, без документа, старый ключ, ручной


async def test_inbox_keeps_only_reference(sqlite_db):
    await _seed(sqlite_db, [(1, 1, "statement", HOUR, "-" + SECRET_AMOUNT)])
    await finance_intake.run_once(SOURCE)
    item = await inbox_repo.get("transaction", "1")
    assert (item.summary, item.account, item.tx_id) == (None, None, 1)


async def _page_ids(**kw):
    seen, before = [], ""
    for _ in range(10):
        page = await feed.inbox("", "", "", before, **kw)
        seen += [m["id"] for m in page["items"]]
        before = page["next"]
        if not before:
            return seen
    raise AssertionError("курсор не закончился")


async def test_feed_paging_keeps_every_row_once(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_INBOX", "on")
    now = utc_naive_now()
    await add(sqlite_db, *[event(n, at=now - timedelta(minutes=n + 1)) for n in range(1, 36)])
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once(SOURCE)
    seen = await _page_ids()
    assert len(seen) == len(set(seen)) and {str(n) for n in range(1, 36)} <= set(seen)  # сообщения не вытеснены строками денег
    assert sum(i.startswith("tx:") for i in seen) == 3


async def test_feed_end_to_end_tiles_counts_and_filters(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_INBOX", "on")
    await add(sqlite_db, event(1))
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once(SOURCE)
    page = await feed.inbox("", "", "", "")
    money = [m for m in page["items"] if m["source"] == "finance"]
    assert len(money) == 3 and all(m["mark"]["tx_id"] for m in money)
    tile = next(t for t in page["sources"] if t["id"] == "finance")
    assert tile["count_24h"] == 3 and tile["last_at"]
    only = await feed.inbox("finance", "", "", "")
    assert {m["source"] for m in only["items"]} == {"finance"}
    assert not [m for m in (await feed.inbox("", "open", "", ""))["items"] if m["source"] == "finance"]  # фильтр задач
    assert not [m for m in (await feed.inbox("", "", "", "", owner="claude"))["items"] if m["source"] == "finance"]
    monkeypatch.setenv("FINANCE_INBOX", "both")
    broken = await feed.inbox("", "", "", "")  # неверный флаг не ломает ленту и действует как on
    assert broken["items"] and any(t["id"] == "finance" for t in broken["sources"])
    monkeypatch.setenv("FINANCE_INBOX", "off")
    assert not any(t["id"] == "finance" for t in (await feed.inbox("", "", "", ""))["sources"])


async def test_feed_finance_rows_match_reaction_and_waiting_filters(sqlite_db, monkeypatch):
    monkeypatch.setenv("FINANCE_INBOX", "on")
    await _seed(sqlite_db, ROWS)
    await finance_intake.run_once(SOURCE)
    outcomes = (("1", "reply_needed", "decided"), ("3", "reply_needed", "closed"), ("7", "to_finance", "decided"))
    for ref, reaction, status in outcomes:
        item = await inbox_repo.get("transaction", ref)
        async with sqlite_db() as s:
            row = await s.get(InboxItemRow, item.id)
            row.reaction, row.status = reaction, status
            await s.commit()

    reaction = await feed.inbox("finance", "", "", "", reaction="reply_needed")
    assert {m["mark"]["tx_id"]: m["waits"] for m in reaction["items"]} == {1: True, 3: False}
    waiting = await feed.inbox("", "", "", "", waiting=True)
    assert [m["mark"]["tx_id"] for m in waiting["items"]] == [1]
    combined = await feed.inbox("finance", "", "", "", reaction="to_finance", waiting=True)
    assert combined["items"] == []
