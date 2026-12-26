"""F5, шаг 2: объяснения в своей таблице за флагом; личный контур, идемпотентность, откат, fin_* не пишется."""
from datetime import timedelta

import pytest
from sqlalchemy import delete, text
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.finance import (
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
    " explained_by TEXT NOT NULL, rule TEXT, confidence REAL, linked_tx_id INTEGER, run_id TEXT, edited_by_owner BOOLEAN NOT NULL DEFAULT 0, explained_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)",
    "CREATE TABLE fin_explain_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, pattern TEXT NOT NULL, explanation TEXT NOT NULL,"
    " direction TEXT, currency TEXT, archived BOOLEAN NOT NULL DEFAULT 0)",
)
REFS = {"mono:k1", "bybit:S"}


def fixed(refs):
    async def provider():
        return set(refs)
    return provider


PAIR = frozenset({frozenset({1, 2})})  # подтверждённый перевод 1 ↔ 2


async def _seed(db, rows):
    async with db() as s:
        for ddl in DDL:
            await s.execute(text(ddl))
        await s.execute(text("INSERT INTO fin_accounts VALUES (1,'mono','Моя','mono:k1'),(2,'bybit','Bybit','bybit:S'),"
                             "(3,'mono','Чужая','mono:k2')"))
        s.add_all([Doc(kind="finance_mono", id="self", body={"accounts": {"k1": {}}}),
                   Doc(kind="finance_mono", id="mother", body={"accounts": {"k2": {}}}),
                   Doc(kind="finance_bybit", id="S", body={"last_sync": "2026-12-19T00:00:00"})])
        for n, account, kind, minutes, amount, cp in rows:
            await s.execute(text("INSERT INTO fin_transactions (id, account_id, op_type, at, amount, currency, counterparty_raw)"
                                 " VALUES (:n,:a,:k,:at,:m,'USD',:cp)"),
                            {"n": n, "a": account, "k": kind, "at": utc_naive_now() - timedelta(minutes=minutes),
                             "m": amount, "cp": cp})
        await s.commit()


async def _count(db, table):
    async with db() as s:
        return await s.scalar(text(f"SELECT count(*) FROM {table}"))


ROWS = [(1, 1, "statement", 60, "-100", None), (2, 2, "deposit", 30, "100", None),  # свой перевод
        (3, 3, "statement", 30, "100", None),  # чужой счёт: контур не пускает, и парой не служит
        (4, 1, "statement", 10, "-7", "SILPO"), (5, 1, "statement", 5, "-9", "unknown shop"),
        (6, 1, "execution", 5, "-1", "SILPO")]  # журнал биржи не проводка


async def test_rules_pass_explains_only_personal_postings(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await explain_answers.add_rule("silpo", "Продукты", direction="out")
    assert await explain_pass.run_rules(fixed(REFS), confirmed=PAIR) == 3
    assert (await explain_view.explanation_of(1))["rule"] == "own_transfer"
    assert (await explain_view.explanation_of(2))["linked_tx_id"] == 1
    assert (await explain_view.explanation_of(4))["explained_by"] == "owner"
    assert [await explain_view.explanation_of(n) for n in (3, 5, 6)] == [None, None, None]  # не угадываем и не выходим за контур


async def test_own_transfer_needs_both_sides_in_scope(sqlite_db):
    await _seed(sqlite_db, ROWS)
    assert await explain_pass.run_rules(fixed({"mono:k1"}), confirmed=PAIR) == 0  # вторая половина (Bybit) вне контура
    assert await explain_pass.run_rules(fixed(set())) == 0  # нет контура — нет объяснений


async def test_connection_marked_as_own_enters_the_live_scope(sqlite_db):
    await _seed(sqlite_db, [(3, 3, "statement", 30, "-7", "SILPO")])
    await explain_answers.add_rule("silpo", "Продукты")
    assert await explain_pass.run_rules(fixed({"mono:k2"})) == 0  # подключение чужое: вставку не пускает живой контур
    async with sqlite_db() as s:
        await s.execute(text("UPDATE console_studio_items SET body = json_set(body, '$.account_owner', 'self') WHERE id = 'mother'"))
        await s.commit()
    assert await explain_pass.run_rules(fixed({"mono:k2"})) == 1


async def test_unconfirmed_matching_pair_is_not_explained(sqlite_db):
    await _seed(sqlite_db, ROWS)
    assert await explain_pass.run_rules(fixed(REFS)) == 0  # сумма и время совпали, но перевод не подтверждён
    assert [await explain_view.explanation_of(n) for n in (1, 2)] == [None, None]


async def test_repeat_is_idempotent_and_first_explanation_stays(sqlite_db):
    await _seed(sqlite_db, ROWS)
    assert await explain_pass.run_rules(fixed(REFS), confirmed=PAIR) == 2
    before = await _count(sqlite_db, "fin_explanations")
    assert await explain_pass.run_rules(fixed(REFS), confirmed=PAIR) == 0
    await explain_answers.add_rule("silpo", "Другое", direction="out")
    assert await explain_pass.run_rules(fixed(REFS), confirmed=PAIR) == 1  # новое правило берёт только ещё не объяснённую
    assert (await explain_view.explanation_of(1))["rule"] == "own_transfer"
    assert await _count(sqlite_db, "fin_explanations") == before + 1


async def test_fin_transactions_untouched_and_rollback_exact(sqlite_db):
    await _seed(sqlite_db, ROWS)
    rule = await explain_answers.add_rule("silpo", "Продукты")
    await explain_pass.run_rules(fixed(REFS), confirmed=PAIR, run_id="r1")
    txs = await _count(sqlite_db, "fin_transactions")
    assert await explain_write.rollback("r1") == 3
    assert await _count(sqlite_db, "fin_explanations") == 0
    assert await _count(sqlite_db, "fin_transactions") == txs and [r.id for r in await explain_owner_rules.rules()] == [rule]


async def test_a_rule_learned_from_an_answer_writes_no_explanation(sqlite_db):
    await _seed(sqlite_db, ROWS)
    async with sqlite_db() as s:
        for column in ("exact BOOLEAN NOT NULL DEFAULT 0", "account_id INTEGER", "rule_key TEXT",
                       "version INTEGER NOT NULL DEFAULT 1", "source_ref TEXT", "answered_at TIMESTAMP",
                       "superseded_by INTEGER", "revoked_at TIMESTAMP", "created_at TIMESTAMP"):
            await s.execute(text(f"ALTER TABLE fin_explain_rules ADD COLUMN {column}"))
        await s.commit()
    assert await explain_answers.add_rule("SILPO", "Продукты", "out", "USD", account_id=1, source_ref="tx:9@a",
                                          answered_at=utc_naive_now())
    await explain_answers.add_rule("sil", "Другое", direction="out")  # слабее ответа и не занимает его место
    await explain_answers.add_rule("unknown", "Прочее", direction="out")
    assert await explain_pass.run_rules(fixed(REFS)) == 1
    assert await explain_view.explanation_of(4) is None  # решает владелец
    assert (await explain_view.explanation_of(5))["explanation"] == "Прочее"


async def test_flag_default_off_and_validated(monkeypatch):
    monkeypatch.delenv("FINANCE_EXPLAIN", raising=False)
    assert explain_view.enabled() is False
    monkeypatch.setenv("FINANCE_EXPLAIN", "on")
    assert explain_view.enabled() is True
    monkeypatch.setenv("FINANCE_EXPLAIN", "both")
    assert explain_view.enabled() is False


async def test_archived_rule_is_ignored(sqlite_db):
    await _seed(sqlite_db, ROWS)
    rule = await explain_answers.add_rule("silpo", "Продукты")
    async with sqlite_db() as s:
        await s.execute(text("UPDATE fin_explain_rules SET archived = 1 WHERE id = :i"), {"i": rule})
        await s.commit()
    assert await explain_pass.run_rules(fixed(REFS), confirmed=PAIR) == 2  # только подтверждённый перевод


async def test_shown_explanation_disappears_on_source_revocation(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await explain_answers.add_rule("silpo", "Продукты")
    await explain_pass.run_rules(fixed(REFS), confirmed=PAIR)
    shown = await explain_view.visible_explanations([1, 2, 4], REFS)
    assert set(shown) == {1, 2, 4} and shown[1]["linked_tx_id"] == 2
    gone = await explain_view.visible_explanations([1, 2, 4], {"mono:k1"})  # ключ Bybit снят
    assert set(gone) == {1, 4} and gone[1]["linked_tx_id"] is None  # вторая половина вне контура не раскрывается
    assert await explain_view.visible_explanations([1, 2, 4], set()) == {}  # нет контура — ничего
    assert await explain_view.explanation_of(2) is not None  # в таблице осталась и вернётся вместе со счётом
    assert set(await explain_view.visible_explanations([1, 2, 4], REFS)) == {1, 2, 4}


async def test_revocation_between_read_and_write_stops_the_explanation(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await explain_answers.add_rule("silpo", "Продукты")
    calls = iter([REFS, REFS, {"mono:k1"}, {"mono:k1"}, {"mono:k1"}])  # ключ Bybit снят после чтения, до записи

    async def revoked():
        return set(next(calls))

    created = await explain_pass.run_rules(revoked, confirmed=PAIR)
    assert created == 1 and await explain_view.explanation_of(4) is not None  # свой счёт остался в контуре
    assert [await explain_view.explanation_of(n) for n in (1, 2)] == [None, None]  # перевод: вторая сторона вне контура


async def test_save_itself_rejects_out_of_scope_even_with_stale_refs(sqlite_db):
    await _seed(sqlite_db, ROWS)
    from vera_shared.finance.explain_rules import Explained
    found = Explained("x", "rule", 0.9, "r")
    assert await explain_write._save(3, found, REFS) is False  # счёт 3 (mono:k2) не в контуре
    assert await explain_write._save(1, found, set()) is False
    assert await explain_write._save(1, Explained("x", "rule", 0.9, "r", 2), {"mono:k1"}) is False  # связанная вне контура
    assert await explain_write._save(1, found, REFS) is True


async def test_rollback_takes_only_its_run_and_keeps_owner_edits(sqlite_db):
    await _seed(sqlite_db, ROWS)
    await explain_answers.add_rule("silpo", "Продукты")
    assert await explain_pass.run_rules(fixed(REFS), confirmed=frozenset(), run_id="r1") == 1  # tx 4
    assert await explain_pass.run_rules(fixed(REFS), confirmed=PAIR, run_id="r2") == 2  # tx 1, 2
    await explain_answers.owner_edit(1, "Мой перевод на Bybit")  # владелец поправил руками строку прохода r2
    assert await explain_write.rollback("r2") == 1  # только tx 2: ручная правка осталась
    assert (await explain_view.explanation_of(1))["explanation"] == "Мой перевод на Bybit"
    assert await explain_view.explanation_of(2) is None and await explain_view.explanation_of(4) is not None  # r1 цел
    assert await explain_write.rollback("r2") == 0  # повтор ничего не трогает
    with pytest.raises(ValueError, match="run_id"):
        await explain_write.rollback("")


async def test_revoked_in_live_source_after_refs_read_writes_nothing(sqlite_db):
    """Отзыв «второй сессией» между чтением refs и вставкой: refs устарел, живой контур уже без счёта."""
    await _seed(sqlite_db, ROWS)
    await explain_answers.add_rule("silpo", "Продукты")
    stale = set(REFS)  # refs прочитан до отзыва
    async with sqlite_db() as s:
        await s.execute(delete(Doc).where(Doc.kind == "finance_mono", Doc.id == "self"))  # Mono self-документ снят
        await s.commit()
    found = explain_rules.Explained("Продукты", "owner", 1.0, "owner_rule:1")
    assert await explain_write._save(4, found, stale) is False  # счёт 1 (mono:k1) уже вне контура
    assert await explain_view.explanation_of(4) is None
    assert await _count(sqlite_db, "fin_explanations") == 0


async def test_bybit_other_key_is_not_live(sqlite_db):
    await _seed(sqlite_db, ROWS)
    async with sqlite_db() as s:
        await s.merge(Doc(kind="finance_bybit", id="NEW", body={"last_sync": "2026-12-20T00:00:00"}))  # ключ сменили
        await s.commit()
    found = explain_rules.Explained("x", "rule", 0.9, "r")
    assert await explain_write._save(2, found, REFS) is False  # счёт bybit:S больше не текущий ключ


async def test_owner_answer_returns_only_the_owners_own_words(sqlite_db):
    await _seed(sqlite_db, ROWS)
    async with sqlite_db() as s:
        await s.execute(text("UPDATE fin_transactions SET status='explained', explanation='Продукты',"
                             " explained_by=CASE id WHEN 4 THEN 'owner' ELSE 'rule' END WHERE id IN (4, 5)"))
        await s.commit()
    assert await explain_view.owner_answer(4) == {"status": "explained", "explanation": "Продукты",
                                                  "explained_by": "owner", "rule": None}
    assert [await explain_view.owner_answer(n) for n in (5, 1)] == [None, None]
