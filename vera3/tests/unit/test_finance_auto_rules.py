"""FIN-07: правило из ответа владельца применяется само, с журналом и отменой (миграция 139).

Данные выдуманные: получатель «SILPO», суммы в единицы долларов.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.finance import (
    auto_journal,
    explain_answers,
    explain_owner_rules,
    explain_pass,
    explain_rules,
    explain_view,
    explain_write,
)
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
    " revoked_at TIMESTAMP, op_type TEXT)",
)
M139 = ("ALTER TABLE fin_explain_rules ADD COLUMN narrowed BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE fin_explain_rules ADD COLUMN auto_from TIMESTAMP",
        "CREATE TABLE fin_auto_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id INTEGER NOT NULL,"
           " rule TEXT NOT NULL, action TEXT NOT NULL, explanation TEXT, run_id TEXT, at TIMESTAMP NOT NULL)")
OFFERS = ("CREATE TABLE financier_suggestions (id INTEGER PRIMARY KEY, kind TEXT, key TEXT, tx_id INTEGER, status TEXT,"
          " decided_by TEXT)")
REFS = {"mono:k1", "bybit:S"}
# Ответ дан час назад об операции 8. 4 и 7 — такие же на двух своих счетах, 9 — на чужом счёте.
ROWS = [(4, 1, 10, "-7"), (7, 2, 5, "-5"), (8, 1, 120, "-3"), (9, 3, 5, "-2")]


def fixed(refs):
    async def provider():
        return set(refs)
    return provider


async def _answer(db, tx_id, words, at):
    """Ответ «и для следующих таких же» на операцию. Возвращает номер действующего правила."""
    async with db() as s:
        tx = (await s.execute(text("SELECT id, account_id, op_type, amount, currency, counterparty_raw"
                                   " FROM fin_transactions WHERE id = :i"), {"i": tx_id})).one()
        assert await explain_answers.add_answer(s, tx, words, at)
        await s.execute(text("UPDATE fin_transactions SET status = 'explained', explained_by = 'owner', explanation = :w,"
                             " explained_at = :at WHERE id = :i"), {"w": words, "at": at, "i": tx_id})
        await s.commit()
    return max(r.id for r in await explain_owner_rules.rules())


async def _set(db, statement, **args):
    async with db() as s:
        await s.execute(text(statement), args)
        await s.commit()


async def _seed(db, *, journal=True):
    async with db() as s:
        for ddl in (*DDL, *(M139 if journal else ())):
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
    at = utc_naive_now() - timedelta(hours=1)
    rule = await _answer(db, 8, "Продукты", at)
    if journal:
        await _set(db, "UPDATE fin_explain_rules SET auto_from = :at", at=at)
    return rule


async def _journal(db):
    async with db() as s:
        return [tuple(r) for r in (await s.execute(text(
            "SELECT tx_id, rule, action FROM fin_auto_journal ORDER BY id"))).all()]


async def test_rule_from_answer_applies_itself_to_the_same_operations_on_any_own_account(sqlite_db):
    rule = await _seed(sqlite_db)
    assert await explain_pass.run_rules(fixed(REFS)) == 2
    for tx_id in (4, 7):  # 7 — другой свой счёт: владелец правило не сужал
        found = await explain_view.explanation_of(tx_id)
        assert (found["explained_by"], found["rule"], found["explanation"]) == ("owner_rule", f"owner_rule:{rule}", "Продукты")
    assert await explain_view.explanation_of(8) is None  # сам ответ владельца: записи кода поверх него нет
    assert await explain_view.explanation_of(9) is None  # чужой счёт вне контура
    assert sorted(await _journal(sqlite_db)) == [(4, f"owner_rule:{rule}", "applied"), (7, f"owner_rule:{rule}", "applied")]
    assert await explain_pass.run_rules(fixed(REFS)) == 0  # повтор ничего не добавляет


async def test_narrowed_rule_stays_on_the_account_of_the_answer(sqlite_db):
    rule = await _seed(sqlite_db)
    assert await explain_owner_rules.narrow_rule(rule) is True
    assert (await explain_owner_rules.rule_history())[0]["narrowed"] is True
    assert await explain_pass.run_rules(fixed(REFS)) == 1
    assert await explain_view.explanation_of(7) is None and await explain_view.explanation_of(4) is not None


async def test_owner_undo_removes_the_write_and_it_is_not_repeated(sqlite_db):
    rule = await _seed(sqlite_db)
    await explain_pass.run_rules(fixed(REFS))
    assert await auto_journal.undo(4) == {"tx_id": 4, "rule": f"owner_rule:{rule}", "explanation": "Продукты"}
    assert await explain_view.explanation_of(4) is None
    assert await explain_pass.run_rules(fixed(REFS)) == 0  # отменённое владельцем код не применяет снова
    assert await explain_pass.apply_rules_to(4, REFS) is False
    assert await auto_journal.undo(4) is None  # снимать больше нечего
    await explain_answers.owner_edit(7, "Подарок")
    assert await auto_journal.undo(7) is None  # ручная правка владельца отменой кода не снимается
    assert [entry["action"] for entry in await auto_journal.entries(REFS)] == ["undone", "applied", "applied"]


async def test_revoking_the_rule_withdraws_what_the_code_wrote(sqlite_db):
    rule = await _seed(sqlite_db)
    await explain_pass.run_rules(fixed(REFS))
    await explain_answers.owner_edit(7, "Подарок")
    assert await explain_owner_rules.revoke_rule(rule) is True
    assert await explain_view.explanation_of(4) is None
    assert (await explain_view.explanation_of(7))["explanation"] == "Подарок"  # ручная правка остаётся
    assert (await _journal(sqlite_db))[-1] == (4, f"owner_rule:{rule}", "revoked")
    assert await explain_pass.run_rules(fixed(REFS)) == 0


async def test_one_operation_is_applied_while_the_financier_reviews_it(sqlite_db):
    await _seed(sqlite_db)
    assert await explain_pass.apply_rules_to(7, REFS) is True
    assert (await explain_view.explanation_of(7))["explained_by"] == "owner_rule"
    assert await explain_pass.apply_rules_to(7, REFS) is False  # уже записано
    assert await explain_pass.apply_rules_to(8, REFS) is False  # на неё ответил сам владелец
    assert await explain_pass.apply_rules_to(9, REFS) is False  # чужой счёт
    assert await explain_pass.apply_rules_to(4, set()) is False  # без контура ничего


async def test_without_migration_139_nothing_is_written(sqlite_db):
    await _seed(sqlite_db, journal=False)
    assert await explain_pass.run_rules(fixed(REFS)) == 0
    assert await explain_pass.apply_rules_to(4, REFS) is False
    assert await auto_journal.undo(4) is None and await auto_journal.entries(REFS) == []


async def test_rule_account_scope_follows_the_owner_narrowing():
    now = utc_naive_now()
    tx = explain_rules.Tx(1, 2, now, Decimal("-7"), "USD", "Shop One")
    wide = explain_rules.OwnerRule(7, "shop one", "Продукты", "out", "USD", exact=True, account_id=1, narrowed=False)
    narrow = explain_rules.OwnerRule(8, "shop one", "Продукты", "out", "USD", exact=True, account_id=1)
    assert explain_rules.owner_rule(tx, [wide]).rule == "owner_rule:7"
    assert explain_rules.owner_rule(tx, [narrow]) is None


async def test_the_answer_covers_past_operations_too(sqlite_db):
    rule = await _seed(sqlite_db)
    # такая же операция за сутки до ответа и до наката 139: ответ владельца относится и к ней
    await _set(sqlite_db, "INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, counterparty_raw)"
                          " VALUES (3, 1, 'statement', :at, -4, 'USD', 'SILPO')", at=utc_naive_now() - timedelta(days=1))
    await _set(sqlite_db, "UPDATE fin_explain_rules SET auto_from = :at", at=utc_naive_now() - timedelta(minutes=7))
    assert await explain_pass.run_rules(fixed(REFS)) == 3
    assert {tx for tx, _, action in await _journal(sqlite_db) if action == "applied"} == {3, 4, 7}
    assert await explain_owner_rules.revoke_rule(rule)  # отзыв правила снимает и записи о прошлых операциях
    assert await explain_view.explanation_of(3) is None


async def test_rule_without_the_next_mark_is_never_written(sqlite_db):
    await _seed(sqlite_db)
    await _set(sqlite_db, "UPDATE fin_explain_rules SET op_type = NULL")  # ответ до отметки «и для следующих»
    assert await explain_pass.run_rules(fixed(REFS)) == 0
    assert await explain_pass.apply_rules_to(4, REFS) is False


async def test_each_account_gets_its_own_answer(sqlite_db):
    first = await _seed(sqlite_db)
    second = await _answer(sqlite_db, 7, "Подарки", utc_naive_now() - timedelta(minutes=30))
    await _set(sqlite_db, "UPDATE fin_explain_rules SET auto_from = :at", at=utc_naive_now() - timedelta(minutes=30))
    await _set(sqlite_db, "INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, counterparty_raw)"
                          " VALUES (6, 2, 'statement', :at, -4, 'USD', 'SILPO')", at=utc_naive_now())
    assert await explain_pass.run_rules(fixed(REFS)) == 2
    assert [(await explain_view.explanation_of(n))["rule"] for n in (4, 6)] == [f"owner_rule:{first}", f"owner_rule:{second}"]


async def test_operation_the_owner_answered_himself_is_left_alone(sqlite_db):
    rule = await _seed(sqlite_db)
    await _set(sqlite_db, "UPDATE fin_transactions SET status='explained', explained_by='owner', explanation='Подарок'"
                          " WHERE id = 4")
    assert await explain_pass.run_rules(fixed(REFS)) == 1
    assert await explain_view.explanation_of(4) is None
    async with sqlite_db() as s:  # ответ пришёл после отбора операций: его видит сверка в самой записи
        assert await auto_journal.allowed(s, 4, f"owner_rule:{rule}") is False


@pytest.mark.parametrize("by, written", [("owner", False), ("financier:revision", True)])
async def test_refused_offer_is_stronger_than_any_rule(sqlite_db, by, written):
    await _seed(sqlite_db)
    await _set(sqlite_db, OFFERS)
    await _set(sqlite_db, "INSERT INTO financier_suggestions VALUES (1, 'explanation', 'owner_rule:99:4', 4, 'rejected', :by)", by=by)
    await explain_pass.run_rules(fixed(REFS))
    assert (await explain_view.explanation_of(4) is not None) is written
    assert await explain_view.explanation_of(7) is not None


@pytest.mark.parametrize("decision", ["revoke", "undo", "narrow"])
async def test_owner_decision_during_the_pass_wins(sqlite_db, decision):
    rule = await _seed(sqlite_db)
    reads = 0

    async def provider():  # контур читается перед каждой записью: решение приходит, когда операции уже отобраны
        nonlocal reads
        reads += 1
        if reads == 2:
            if decision == "revoke":
                await explain_owner_rules.revoke_rule(rule)
            elif decision == "narrow":
                await explain_owner_rules.narrow_rule(rule)
            else:
                assert await explain_pass.apply_rules_to(7, REFS) and await auto_journal.undo(7)
        return set(REFS)

    assert await explain_pass.run_rules(provider) == (0 if decision == "revoke" else 1)
    assert await explain_view.explanation_of(7) is None


async def test_replaced_rule_can_still_be_revoked_with_its_writes(sqlite_db):
    old = await _seed(sqlite_db)
    await explain_pass.run_rules(fixed(REFS))
    new = await _answer(sqlite_db, 8, "Подарки", utc_naive_now())
    assert await explain_owner_rules.revoke_rule(old) is True and await explain_owner_rules.revoke_rule(old) is False
    assert await explain_view.explanation_of(4) is None and await explain_view.explanation_of(7) is None
    assert [r.id for r in await explain_owner_rules.rules()] == [new]


async def test_narrowing_withdraws_other_accounts_and_widening_is_not_retroactive(sqlite_db):
    rule = await _seed(sqlite_db)
    await explain_pass.run_rules(fixed(REFS))
    assert await explain_owner_rules.narrow_rule(rule) is True
    assert await explain_view.explanation_of(7) is None and await explain_view.explanation_of(4) is not None
    assert (await _journal(sqlite_db))[-1] == (7, f"owner_rule:{rule}", "revoked")
    assert await explain_owner_rules.narrow_rule(rule, False) is True
    assert await explain_pass.run_rules(fixed(REFS)) == 0  # операция 7 раньше расширения


async def test_rolled_back_pass_is_not_repeated(sqlite_db):
    await _seed(sqlite_db)
    assert await explain_pass.run_rules(fixed(REFS), run_id="r1") == 2
    assert await explain_write.rollback("r1") == 2
    assert await explain_pass.run_rules(fixed(REFS)) == 0


async def test_undo_blocks_a_later_rule_too(sqlite_db):
    await _seed(sqlite_db)
    await explain_pass.run_rules(fixed(REFS))
    await auto_journal.undo(4)
    await _answer(sqlite_db, 8, "Подарки", utc_naive_now() - timedelta(minutes=20))
    await _set(sqlite_db, "UPDATE fin_explain_rules SET auto_from = :at", at=utc_naive_now() - timedelta(minutes=20))
    assert await explain_pass.run_rules(fixed(REFS)) == 0


async def test_different_answers_on_other_accounts_explain_nothing():
    tx = explain_rules.Tx(1, 3, utc_naive_now(), Decimal("-7"), "USD", "Shop One", op_type="card")

    def rule(n, words, account, **more):
        return explain_rules.OwnerRule(n, "shop one", words, "out", "USD", exact=True, account_id=account,
                                       **{"op_type": "card", "narrowed": False, **more})
    first, same, other = rule(1, "Продукты", 1), rule(2, " продукты ", 2), rule(3, "Подарки", 2)
    weak = explain_rules.OwnerRule(9, "shop", "Покупка")
    assert explain_rules.owner_rule(tx, [first, same]).explanation.strip().casefold() == "продукты"
    assert explain_rules.owner_rule(tx, [first, other, weak]) is None
    legacy = rule(4, "Подарки", 2, op_type=None, narrowed=True)
    assert explain_rules.owner_rule(tx, [first, legacy]) is None  # прежний ответ расходится: нужен вопрос
    assert explain_rules.owner_rule(tx, [first, rule(5, "Подарки", 2, narrowed=True)]).rule == "owner_rule:1"
    assert explain_rules.owner_rule(tx, [first, other, rule(6, "Ремонт", 3)]).rule == "owner_rule:6"  # свой счёт первым


async def test_after_a_revocation_the_rule_of_another_account_does_not_step_in(sqlite_db):
    first = await _seed(sqlite_db)
    at = utc_naive_now() - timedelta(minutes=50)
    await _set(sqlite_db, "UPDATE fin_transactions SET at = :at WHERE id = 7", at=at)
    second = await _answer(sqlite_db, 7, "Продукты", at)  # тот же ответ на втором счёте
    await _set(sqlite_db, "UPDATE fin_explain_rules SET auto_from = :at", at=at)
    assert await explain_pass.run_rules(fixed(REFS)) == 1
    assert (await explain_view.explanation_of(4))["rule"] == f"owner_rule:{first}"
    assert await explain_owner_rules.revoke_rule(first)
    await _set(sqlite_db, "INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, counterparty_raw)"
                          " VALUES (10, 1, 'statement', :at, -4, 'USD', 'SILPO')", at=utc_naive_now())
    assert await explain_pass.run_rules(fixed(REFS)) == 0  # ни снятая операция, ни новая на этом счёте
    assert await explain_pass.apply_rules_to(4, REFS) is False and await explain_pass.apply_rules_to(10, REFS) is False
    assert second in {r.id for r in await explain_owner_rules.rules()}


async def test_a_new_answer_keeps_the_owner_narrowing(sqlite_db):
    rule = await _seed(sqlite_db)
    assert await explain_owner_rules.narrow_rule(rule)
    newer = await _answer(sqlite_db, 4, "Подарки", utc_naive_now() - timedelta(minutes=9))
    live, = await explain_owner_rules.rules()
    assert (live.id, live.narrowed) == (newer, True)
    await _set(sqlite_db, "UPDATE fin_explain_rules SET auto_from = answered_at")
    assert await explain_pass.run_rules(fixed(REFS)) == 0  # на другом счёте новая версия тоже не действует


async def test_half_of_an_own_transfer_is_not_explained_by_a_rule(sqlite_db):
    await _seed(sqlite_db)
    await _set(sqlite_db, "INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, counterparty_raw)"
                          " SELECT 11, 2, 'statement', at, 7, 'USD', 'Зачисление' FROM fin_transactions WHERE id = 4")
    assert await explain_pass.run_rules(fixed(REFS)) == 1
    assert await explain_view.explanation_of(4) is None and await explain_view.explanation_of(7) is not None


async def test_migration_rollback_is_not_an_owner_decision(sqlite_db):
    await _seed(sqlite_db)
    assert await explain_pass.run_rules(fixed(REFS)) == 2
    assert await auto_journal.undo(7)
    await _set(sqlite_db, "INSERT INTO fin_auto_journal (tx_id, rule, action, at)"  # как `rollback/139_…down.sql`
                          " SELECT tx_id, rule, 'rolled_back', :at FROM fin_explanations", at=utc_naive_now())
    await _set(sqlite_db, "DELETE FROM fin_explanations")
    assert await explain_pass.run_rules(fixed(REFS)) == 1  # 4 записана снова, отмена 7 не забыта
    assert await explain_view.explanation_of(7) is None and await explain_view.explanation_of(4) is not None


async def test_narrowing_survives_a_revocation_and_a_new_answer(sqlite_db):
    rule = await _seed(sqlite_db)
    assert await explain_owner_rules.narrow_rule(rule) and await explain_owner_rules.revoke_rule(rule)
    newer = await _answer(sqlite_db, 4, "Подарки", utc_naive_now() + timedelta(seconds=1))
    live, = await explain_owner_rules.rules()
    assert (live.id, live.narrowed) == (newer, True)


async def test_journal_shows_only_the_current_accounts(sqlite_db):
    await _seed(sqlite_db)
    assert await explain_pass.run_rules(fixed(REFS)) == 2
    assert [entry["tx_id"] for entry in await auto_journal.entries({"mono:k1"})] == [4]
    assert await auto_journal.entries(set()) == []


async def test_card_repeat_exact_and_revocable(sqlite_db):
    from dashboard.console.finance import review_queue
    from vera_shared.finance import repo

    await _seed(sqlite_db)
    await _set(sqlite_db, "ALTER TABLE fin_transactions ADD COLUMN external_hash TEXT")
    await _set(sqlite_db, "UPDATE fin_transactions SET op_type='card', external_hash='bybit-card:' || id,"
               " account_id=2, amount=-5, counterparty_raw='SILPO'")
    await _set(sqlite_db, "UPDATE fin_transactions SET status='explained', explained_by='owner',"
               " explanation='Groceries' WHERE id=8")
    await _set(sqlite_db, "UPDATE fin_transactions SET amount=-5.01 WHERE id=4")
    await _set(sqlite_db, "UPDATE fin_transactions SET currency='EUR' WHERE id=9")
    at = utc_naive_now() - timedelta(hours=1)
    rule = await _answer(sqlite_db, 8, "Groceries", at)
    await _set(sqlite_db, "UPDATE fin_explain_rules SET auto_from=:at", at=at)
    row = {"origin": "candidate", "explained_by": "owner_rule", "needs_review": False}
    assert not review_queue.waiting(row) and not review_queue.settled(row)
    hashes = ["bybit-card:7", "bybit-card:4"]
    assert await explain_pass.run_rules(fixed(REFS)) == 1
    assert await explain_pass.run_rules(fixed(REFS)) == 0
    assert await repo.card_repeats("bybit:S", hashes) == {"bybit-card:7": "Groceries"}
    assert await repo.card_repeats("bybit:other", hashes) == {}
    assert not await repo.owner_explanations(REFS, hashes)
    await explain_owner_rules.revoke_rule(rule)
    assert not await repo.card_repeats("bybit:S", hashes)
