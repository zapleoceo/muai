"""FIN-07: правило из ответа владельца применяется само, с журналом и отменой (миграция 139).

Данные выдуманные: получатель «SILPO», суммы в единицы долларов.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.finance import auto_journal, explain_repo, explain_rules
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio

DDL = (
    "CREATE TABLE fin_accounts (id INTEGER PRIMARY KEY, source TEXT, name TEXT, provider_ref TEXT)",
    "CREATE TABLE fin_transactions (id INTEGER PRIMARY KEY, account_id INTEGER, op_type TEXT, at TIMESTAMP,"
    " amount NUMERIC, currency TEXT, counterparty_raw TEXT, description TEXT, status TEXT, explanation TEXT,"
    " explained_by TEXT, confidence REAL, explained_at TIMESTAMP)",
    "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, status TEXT NOT NULL, explanation TEXT,"
    " explained_by TEXT NOT NULL, rule TEXT, confidence REAL, linked_tx_id INTEGER, run_id TEXT,"
    " edited_by_owner BOOLEAN NOT NULL DEFAULT 0, explained_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
    "CREATE TABLE fin_explain_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, pattern TEXT NOT NULL,"
    " explanation TEXT NOT NULL, direction TEXT, currency TEXT, archived BOOLEAN NOT NULL DEFAULT 0,"
    " created_at TIMESTAMP, exact BOOLEAN NOT NULL DEFAULT 0, account_id INTEGER, rule_key TEXT,"
    " version INTEGER NOT NULL DEFAULT 1, source_ref TEXT, answered_at TIMESTAMP, superseded_by INTEGER,"
    " revoked_at TIMESTAMP, op_type TEXT, narrowed BOOLEAN NOT NULL DEFAULT 0)",
)
JOURNAL = ("CREATE TABLE fin_auto_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id INTEGER NOT NULL,"
           " rule TEXT NOT NULL, action TEXT NOT NULL, explanation TEXT, run_id TEXT, at TIMESTAMP NOT NULL)")
REFS = {"mono:k1", "bybit:S"}
# Ответ дан час назад. 4 и 7 — после него на двух своих счетах, 8 — до ответа, 9 — на чужом счёте.
ROWS = [(4, 1, 10, "-7"), (7, 2, 5, "-5"), (8, 1, 120, "-3"), (9, 3, 5, "-2")]


def fixed(refs):
    async def provider():
        return set(refs)
    return provider


async def _seed(db, *, journal=True):
    async with db() as s:
        for ddl in (*DDL, *((JOURNAL,) if journal else ())):
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Моя','mono:k1'),(2,'bybit','Bybit','bybit:S'),"
                             "(3,'mono','Чужая','mono:k2')"))
        s.add_all([Doc(kind="finance_mono", id="self", body={"accounts": {"k1": {}}}),
                   Doc(kind="finance_mono", id="mother", body={"accounts": {"k2": {}}}),
                   Doc(kind="finance_bybit", id="S", body={"last_sync": "2026-12-19T00:00:00"})])
        for n, account, minutes, amount in ROWS:
            await s.execute(text("INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency,"
                                 " counterparty_raw) VALUES (:n,:a,'statement',:at,:m,'USD','SILPO')"),
                            {"n": n, "a": account, "at": utc_naive_now() - timedelta(minutes=minutes), "m": amount})
        await s.commit()
    return await explain_repo.add_rule("SILPO", "Продукты", "out", "USD", account_id=1, source_ref="tx:1@a",
                                       answered_at=utc_naive_now() - timedelta(hours=1))


async def _journal(db):
    async with db() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT tx_id, rule, action FROM fin_auto_journal ORDER BY id"))).all()]


async def test_rule_from_answer_applies_itself_to_later_operations_on_any_own_account(sqlite_db):
    rule = await _seed(sqlite_db)
    assert await explain_repo.run_rules(fixed(REFS)) == 2
    for tx_id in (4, 7):  # 7 — другой свой счёт: владелец правило не сужал
        found = await explain_repo.explanation_of(tx_id)
        assert (found["explained_by"], found["rule"], found["explanation"]) == ("owner_rule", f"owner_rule:{rule}", "Продукты")
    assert await explain_repo.explanation_of(8) is None  # раньше ответа: прошлые задним числом не меняются
    assert await explain_repo.explanation_of(9) is None  # чужой счёт вне контура
    assert await _journal(sqlite_db) == [(4, f"owner_rule:{rule}", "applied"), (7, f"owner_rule:{rule}", "applied")]
    assert await explain_repo.run_rules(fixed(REFS)) == 0  # повтор ничего не добавляет


async def test_narrowed_rule_stays_on_the_account_of_the_answer(sqlite_db):
    rule = await _seed(sqlite_db)
    assert await explain_repo.narrow_rule(rule) is True
    assert (await explain_repo.rule_history())[0]["narrowed"] is True
    assert await explain_repo.run_rules(fixed(REFS)) == 1
    assert await explain_repo.explanation_of(7) is None and await explain_repo.explanation_of(4) is not None


async def test_owner_undo_removes_the_write_and_it_is_not_repeated(sqlite_db):
    rule = await _seed(sqlite_db)
    await explain_repo.run_rules(fixed(REFS))
    assert await auto_journal.undo(4) == {"tx_id": 4, "rule": f"owner_rule:{rule}", "explanation": "Продукты"}
    assert await explain_repo.explanation_of(4) is None
    assert await explain_repo.run_rules(fixed(REFS)) == 0  # отменённое владельцем код не применяет снова
    assert await explain_repo.apply_rules_to(4, REFS) is False
    assert await auto_journal.undo(4) is None  # снимать больше нечего
    await explain_repo.owner_edit(7, "Подарок")
    assert await auto_journal.undo(7) is None  # ручная правка владельца отменой кода не снимается
    assert [entry["action"] for entry in await auto_journal.entries()] == ["undone", "applied", "applied"]


async def test_revoking_the_rule_withdraws_what_the_code_wrote(sqlite_db):
    rule = await _seed(sqlite_db)
    await explain_repo.run_rules(fixed(REFS))
    await explain_repo.owner_edit(7, "Подарок")
    assert await explain_repo.revoke_rule(rule) is True
    assert await explain_repo.explanation_of(4) is None
    assert (await explain_repo.explanation_of(7))["explanation"] == "Подарок"  # ручная правка остаётся
    assert (await _journal(sqlite_db))[-1] == (4, f"owner_rule:{rule}", "revoked")
    assert await explain_repo.run_rules(fixed(REFS)) == 0


async def test_one_operation_is_applied_while_the_financier_reviews_it(sqlite_db):
    await _seed(sqlite_db)
    assert await explain_repo.apply_rules_to(7, REFS) is True
    assert (await explain_repo.explanation_of(7))["explained_by"] == "owner_rule"
    assert await explain_repo.apply_rules_to(7, REFS) is False  # уже записано
    assert await explain_repo.apply_rules_to(8, REFS) is False  # раньше ответа
    assert await explain_repo.apply_rules_to(9, REFS) is False  # чужой счёт
    assert await explain_repo.apply_rules_to(4, set()) is False  # без контура ничего


async def test_without_migration_139_nothing_is_written(sqlite_db):
    await _seed(sqlite_db, journal=False)
    assert await explain_repo.run_rules(fixed(REFS)) == 0
    assert await explain_repo.apply_rules_to(4, REFS) is False
    assert await auto_journal.undo(4) is None and await auto_journal.entries() == []


async def test_rule_account_scope_follows_the_owner_narrowing():
    now = utc_naive_now()
    tx = explain_rules.Tx(1, 2, now, Decimal("-7"), "USD", "Shop One")
    wide = explain_rules.OwnerRule(7, "shop one", "Продукты", "out", "USD", exact=True, account_id=1, narrowed=False)
    narrow = explain_rules.OwnerRule(8, "shop one", "Продукты", "out", "USD", exact=True, account_id=1)
    assert explain_rules.owner_rule(tx, [wide]).rule == "owner_rule:7"
    assert explain_rules.owner_rule(tx, [narrow]) is None
