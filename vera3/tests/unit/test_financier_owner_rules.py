"""Ответ владельца становится правилом для таких же операций: точный получатель, подтверждённый счёт, версия, отзыв.

Данные выдуманные: получатели «Shop One», суммы в единицы долларов.
"""
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from dashboard.console.financier import (
    backlog,
    backlog_answers,
    backlog_queue,
    backlog_reads,
    backlog_state,
    deps_ledger,
    deps_plan,
    hidden_offers,
    open_questions,
    pair_questions,
    suggestion_groups,
    suggestions,
)
from financier_support import NOW, ddl, install, sql
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    COLUMNS,
    DONE,
    _add,
    _model,
    clock,
)
from test_financier_passes import CTX, _sim
from vera_shared.finance import (
    explain_answers,
    explain_owner_rules,
    explain_pass,
    explain_questions,
    explain_rules,
    explain_view,
    explain_write,
    feed,
)

pytestmark = pytest.mark.asyncio
F5 = ("CREATE TABLE fin_explain_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, pattern TEXT NOT NULL,"
      " explanation TEXT NOT NULL, direction TEXT, currency TEXT, archived BOOLEAN NOT NULL DEFAULT 0,"
      " created_at TIMESTAMP, exact BOOLEAN NOT NULL DEFAULT 0, account_id INTEGER, rule_key TEXT,"
      " version INTEGER NOT NULL DEFAULT 1, source_ref TEXT, answered_at TIMESTAMP, superseded_by INTEGER,"
      " revoked_at TIMESTAMP, op_type TEXT)",
      "CREATE TABLE fin_explanations (tx_id INTEGER PRIMARY KEY, status TEXT DEFAULT 'explained', explanation TEXT,"
      " explained_by TEXT, rule TEXT, confidence REAL, linked_tx_id INTEGER, run_id TEXT,"
      " edited_by_owner BOOLEAN NOT NULL DEFAULT 0, explained_at TIMESTAMP)",
      "CREATE TABLE fin_auto_journal (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id INTEGER, rule TEXT, action TEXT,"
      " explanation TEXT, run_id TEXT, at TIMESTAMP)")
INDEXES = ("CREATE UNIQUE INDEX ux_rules_source ON fin_explain_rules (source_ref) WHERE source_ref IS NOT NULL",
           "CREATE UNIQUE INDEX ux_rules_live ON fin_explain_rules (rule_key) WHERE rule_key IS NOT NULL AND NOT archived",
           "CREATE UNIQUE INDEX ux_rules_version ON fin_explain_rules (rule_key, version) WHERE rule_key IS NOT NULL")
HOUR = timedelta(hours=1)
CLOCKED = (explain_answers, explain_owner_rules)  # где запросы правил берут utc_naive_now


@pytest_asyncio.fixture
async def rules_db(sqlite_db, monkeypatch, clock):  # noqa: F811
    f7 = await _sim(sqlite_db, monkeypatch)
    await ddl(sqlite_db, F5)
    for statement in INDEXES:
        await sql(sqlite_db, statement)
    install(monkeypatch, f7, {"vera_shared.finance.explain_rules": explain_rules,
                              "vera_shared.finance.explain_owner_rules": explain_owner_rules,
                              "vera_shared.finance.explain_pass": explain_pass,
                              "vera_shared.finance.explain_view": explain_view,
                              "vera_shared.finance.explain_write": explain_write})
    for module in CLOCKED:  # часы правил владельца: ответ, замена, отзыв, сужение, ручная правка
        monkeypatch.setattr(module, "utc_naive_now", clock)
    for statement in (*COLUMNS, "ALTER TABLE fin_transactions ADD COLUMN confidence REAL",
                      "ALTER TABLE fin_transactions ADD COLUMN category TEXT"):
        await sql(sqlite_db, statement)
    await sql(sqlite_db, "DELETE FROM fin_transactions")
    await sql(sqlite_db, "DELETE FROM event_money")
    return sqlite_db


async def _answer(_db, ident, words, at, *, future=True):
    """Ответ с экрана: `future` — отметка «и для следующих таких же»."""
    with pytest.MonkeyPatch.context() as patch:
        for module in (feed, *CLOCKED):
            patch.setattr(module, "utc_naive_now", lambda: at)
        return await feed.classify({*CTX.refs, "mono:k2"}, ident, words, future=future)


async def _rules(db):
    return await sql(db, "SELECT id, pattern, explanation, archived, version, source_ref, superseded_by,"
                         " revoked_at IS NOT NULL FROM fin_explain_rules ORDER BY id")


async def _offers():
    return [(r["key"], r["tx_id"], r["payload"]["explanation"], r["payload"].get("version"))
            for r in await suggestions.open_list() if r["payload"].get("source") == "owner_rule"]


async def _seed_shop(db, clock):  # noqa: F811
    await _add(db, 1, name="Shop One", amount="-7", at="2026-01-05 09:00:00")
    await _add(db, 2, name="shop  ONE ", amount="-9", at="2026-01-06 09:00:00")
    await _add(db, 3, name="Shop One Plus", amount="-7", at="2026-01-07 09:00:00")  # похожий, но другой получатель
    assert (await backlog.backlog_pass(CTX))["left"] == 0  # всё разобрано кодом до ответа
    clock.now = NOW + HOUR
    await _answer(db, 1, "Продукты", clock.now)
    clock.now = NOW + 2 * HOUR


async def test_answer_becomes_rule_and_old_operation_is_explained_without_model(rules_db, clock):  # noqa: F811
    await _seed_shop(rules_db, clock)
    ask, calls = _model(DONE)
    state = await backlog.backlog_pass(CTX, ask)
    assert not calls  # модель не зовётся
    assert state["result"] == {"explained": 2}  # сам ответ и старая операция того же получателя
    (rule, pattern, words, archived, version, ref, _, revoked), = await _rules(rules_db)
    assert (pattern, words, archived, version, revoked) == ("shop one", "Продукты", 0, 1, 0)
    assert ref.startswith("tx:1@2026-12-19T11:00")
    assert await _offers() == [(f"owner_rule:{rule}:2", 2, "Продукты", 1)]
    progress = await backlog_queue.progress(CTX.refs, state["rules_version"], clock.now)
    assert (progress["done"], progress["unknown"]) == (2, 1)  # «Shop One Plus» не затронут
    # повтор ничего не добавляет
    clock.now = NOW + 3 * HOUR
    again = await backlog.backlog_pass(CTX, ask)
    assert again["result"] == {} and len(await _rules(rules_db)) == 1
    assert len(await suggestions.open_list()) == 1 and not calls
    # денежные факты не меняются: статус только у ответа владельца, связей и объяснений F5 нет
    assert await sql(rules_db, "SELECT id FROM fin_transactions WHERE status IS NOT NULL") == [(1,)]
    assert await sql(rules_db, "SELECT count(*) FROM fin_tx_links") == [(0,)]
    assert await sql(rules_db, "SELECT count(*) FROM fin_explanations") == [(0,)]


async def test_one_answer_covers_facebook_charges_whose_code_changes(rules_db, clock):  # noqa: F811
    for ident, name in enumerate(("FACEBK *AB1CD2EF42", "FACEBK *XYZKLMNP42", "FACEBK *7Q8W9ERT42", "FACEBK SHOP"), 1):
        await _add(rules_db, ident, name=name, amount=f"-{ident}", at=f"2026-01-0{ident} 09:00:00")
    ask, _ = _model('{"tool": "owner.ask", "args": {"question": "Что это?"}}', DONE)
    await backlog.backlog_pass(CTX, ask)
    asked = [r["payload"]["similar"]["tx_ids"] for r in await suggestions.open_list() if r["payload"].get("similar")]
    assert [1, 2, 3] in asked  # один вопрос на все списания
    clock.now = NOW + HOUR
    await _answer(rules_db, 1, "Реклама", clock.now)
    clock.now = NOW + 2 * HOUR
    await backlog.backlog_pass(CTX, ask)
    (rule, pattern, *_), = await _rules(rules_db)
    assert pattern == "facebk"
    assert sorted(await _offers()) == [(f"owner_rule:{rule}:{i}", i, "Реклама", 1) for i in (2, 3)]


async def _shop_named_later(db, *ids):
    """Как bybit_sync после повторного чтения: магазин в описании и получателе той же строки."""
    for ident in ids:
        await sql(db, "UPDATE fin_transactions SET counterparty_raw='Shop One', updated_at=:at,"
                      " description='Покупка по карте · Shop One' WHERE id=:i", {"i": ident, "at": NOW + HOUR})


async def test_shop_named_later_replaces_the_questions_and_an_answer_becomes_a_rule(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _add(rules_db, ident, name=None, amount="-7", at=f"2026-01-0{ident} 09:00:00")
        await sql(rules_db, "UPDATE fin_transactions SET description='Покупка по карте · Bybit' WHERE id=:i", {"i": ident})
    await suggestions.ask_owner(3, {"question": "Что это?"})  # прежний вопрос об одной операции
    question = '{"tool": "owner.ask", "args": {"question": "Что за магазин?"}}'
    ask, calls = _model(question, DONE)
    await backlog.backlog_pass(CTX, ask)
    assert len(await suggestions.open_list()) == 2 and not calls  # общий без магазина и отдельный
    clock.now = NOW + 2 * HOUR
    await _shop_named_later(rules_db, 1, 2, 3)
    await backlog.backlog_pass(CTX, ask)
    asked, = await suggestions.open_list()  # один вопрос на магазин, прежние закрыты кодом и остались в истории
    assert asked["payload"]["similar"]["tx_ids"] == [1, 2, 3] and len(calls) == 2
    closed = await sql(rules_db, "SELECT decided_by FROM financier_suggestions WHERE status='rejected'")
    assert closed == [("financier:revision",)] * 2
    clock.now = NOW + 3 * HOUR
    await _answer(rules_db, 1, "Продукты", clock.now)
    clock.now = NOW + 4 * HOUR
    await backlog.backlog_pass(CTX, ask)
    assert len(calls) == 2
    (rule, pattern, words, *_), = await _rules(rules_db)
    assert (pattern, words) == ("shop one", "Продукты")
    assert sorted(await _offers()) == [(f"owner_rule:{rule}:{i}", i, "Продукты", 1) for i in (2, 3)]


@pytest.mark.parametrize("group, answered, closed", [([1, 2], False, True), ([1, 2], True, False), ([1], False, False)])
async def test_single_question_closes_only_while_the_group_covers_it(rules_db, group, answered, closed):
    for ident in (1, 2):
        await _add(rules_db, ident, name="Shop One")
    await suggestions.ask_owner(1, {"question": "?", "similar": {"tx_ids": group}})
    await suggestions.ask_owner(2, {"question": "?"})
    if answered:
        await _answer(rules_db, 2, "Продукты", NOW)
    await pair_questions.close_covered(2, NOW)
    assert [row["tx_id"] for row in await suggestions.open_list()].count(2) == (0 if closed else 1)


async def test_revoked_rule_returns_its_operations_once_and_explains_nothing_new(rules_db, clock):  # noqa: F811
    await _seed_shop(rules_db, clock)
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    (rule, *_), = await _rules(rules_db)
    clock.now = NOW + 3 * HOUR
    assert await explain_owner_rules.revoke_rule(rule) and not await explain_owner_rules.revoke_rule(rule)
    await _add(rules_db, 5, name="Shop One", amount="-4", at="2026-01-08 09:00:00")  # новая операция после отзыва
    clock.now = NOW + 4 * HOUR
    ask, calls = _model(DONE)
    state = await backlog.backlog_pass(CTX, ask)
    # ответ владельца остался объяснением своей операции (её вход не изменился); операция 2 вернулась один раз
    # и вместе с новой ушла к модели одним разбором группы
    assert state["result"] == {"known_group": 1, "reviewed": 1, "unchanged": 1} and len(calls) == 1
    assert await _offers() == [] and await explain_owner_rules.rules() == []
    (_, _, _, archived, version, _, _, revoked), = await _rules(rules_db)
    assert (archived, version, revoked) == (1, 1, 1)  # строка осталась в истории
    clock.now = NOW + 5 * HOUR
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {} and len(calls) == 1  # не по кругу
    history, = await explain_owner_rules.rule_history()
    assert (history["state"], history["version"]) == ("revoked", 1)


@pytest.mark.parametrize("second_after", [2.5, 4])  # повторный ответ записан до отзыва или ещё не прочитан
async def test_revocation_covers_every_same_answer_given_before_it(rules_db, clock, second_after):  # noqa: F811
    for ident in (1, 2):
        await _add(rules_db, ident, name="Shop One")
    ask, _ = _model(DONE)
    await _answer(rules_db, 1, "Продукты", NOW + HOUR)
    clock.now = NOW + 2 * HOUR
    await backlog.backlog_pass(CTX, ask)
    rule, = await explain_owner_rules.rules()
    await _answer(rules_db, 2, "Продукты", NOW + second_after * HOUR)
    clock.now = NOW + 3 * HOUR
    if second_after < 3:
        await backlog.backlog_pass(CTX, ask)
    assert [r.id for r in await explain_owner_rules.rules()] == [rule.id]  # второго правила нет
    clock.now = NOW + 5 * HOUR
    assert await explain_owner_rules.revoke_rule(rule.id)
    await _add(rules_db, 3, name="Shop One")
    for hour in (6, 7):
        clock.now = NOW + hour * HOUR
        await backlog.backlog_pass(CTX, ask)
        assert await explain_owner_rules.rules() == [] and await suggestions.open_list() == []
        found, = (await backlog_answers.answers(CTX.refs)).values()
        assert (found.tx_id, found.rejected_at, found.rest["tx_ids"]) == (2, NOW + 5 * HOUR, [3])
    # новый ответ после отзыва с тем же текстом снова действует
    await _answer(rules_db, 3, "Продукты", NOW + 8 * HOUR)
    await _add(rules_db, 4, name="Shop One")
    found, = (await backlog_answers.answers(CTX.refs)).values()
    assert (found.tx_id, found.rejected_at, found.rest) == (3, None, None)  # операцию 4 уже объясняет правило
    clock.now = NOW + 9 * HOUR
    await backlog.backlog_pass(CTX, ask)
    rule, = await explain_owner_rules.rules()
    assert await _offers() == [(f"owner_rule:{rule.id}:4", 4, "Продукты", rule.version)]


async def test_group_keeps_to_the_account_and_to_owner_words(rules_db, clock):  # noqa: F811
    refs = {*CTX.refs, "mono:k2"}
    for ident in range(1, 6):
        await _add(rules_db, ident, name="Shop One")
    await sql(rules_db, "UPDATE fin_transactions SET account_id = 2 WHERE id > 2")
    await _answer(rules_db, 1, "Продукты", NOW, future=False)
    # служебные записи: объяснение правила в операции и строка F5 без ручной правки владельца
    await sql(rules_db, "UPDATE fin_transactions SET status='explained', explained_by='rule', explanation='Догадка',"
                        " explained_at=:at WHERE id = 3", {"at": NOW + HOUR})
    await sql(rules_db, "INSERT INTO fin_explanations (tx_id, explanation, explained_by, explained_at) VALUES"
                        " (4, 'Служебное', 'owner', :at)", {"at": NOW + HOUR})
    (group, found), = (await backlog_answers.answers(refs)).items()
    assert (found.explanation, found.tx_ids, found.rest["tx_ids"]) == ("Продукты", [1, 2], [2])
    # тот же ответ на втором счёте и отзыв только его правила
    await _answer(rules_db, 5, "Продукты", NOW + HOUR)
    await _answer(rules_db, 2, "Продукты", NOW + HOUR)
    assert len(await explain_owner_rules.rules()) == 2
    clock.now = NOW + 2 * HOUR
    assert await explain_owner_rules.revoke_rule(next(r.id for r in await explain_owner_rules.rules() if r.account_id == 2))
    found = await backlog_answers.answers(refs)
    assert found[group].rejected_at is None
    assert [a.rejected_at for key, a in found.items() if key != group] == [clock.now]


async def test_offers_made_before_groups_were_split_by_account_are_honoured(rules_db, clock):  # noqa: F811
    for ident in (1, 2):
        await _add(rules_db, ident, name="Shop One")
    await _answer(rules_db, 1, "Продукты", NOW, future=False)
    (group, found), = (await backlog_answers.answers(CTX.refs)).items()
    old = suggestion_groups.answer_key(group.partition("@")[0], "Продукты")
    await suggestion_groups.share_answer(old.rpartition(":")[0], found)
    await suggestion_groups.share_answer(group, found)
    offer, = await suggestions.open_list()  # прежнее общее предложение заменено, а не удвоено
    assert offer["key"] == suggestion_groups.answer_key(group, "Продукты")
    await sql(rules_db, "UPDATE financier_suggestions SET key = :k", {"k": old})
    assert await suggestions.reject(offer["id"])
    found, = (await backlog_answers.answers(CTX.refs)).values()
    assert found.rejected_at == clock.now


async def test_later_contradicting_answer_wins_and_earlier_stays_in_history(rules_db, clock):  # noqa: F811
    await _seed_shop(rules_db, clock)
    await _add(rules_db, 4, name="Shop One", amount="-5", at="2026-01-09 09:00:00")
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    first, = await _rules(rules_db)
    clock.now = NOW + 3 * HOUR
    await _answer(rules_db, 2, "Подарки", clock.now)
    clock.now = NOW + 4 * HOUR
    state = await backlog.backlog_pass(CTX, _model(DONE)[0])
    assert state["result"]
    old, new = await _rules(rules_db)
    assert (old[3], old[6], new[2], new[3], new[4]) == (1, new[0], "Подарки", 0, 2)
    assert await _offers() == [(f"owner_rule:{new[0]}:4", 4, "Подарки", 2)]  # прежнее предложение снято, дубля нет
    assert [r["state"] for r in await explain_owner_rules.rule_history()] == ["active", "superseded"]
    assert first[0] == old[0]


async def test_failure_between_rule_and_queue_loses_nothing(rules_db, clock, monkeypatch):  # noqa: F811
    await _seed_shop(rules_db, clock)
    real = backlog_queue.due

    async def broken(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(backlog_queue, "due", broken)
    await backlog.guarded(CTX, _model(DONE)[0])
    assert (await backlog_state.state())["error_kind"] == "TimeoutError"
    assert len(await _rules(rules_db)) == 1 and await _offers() == []  # правило записано, возврата ещё не было
    monkeypatch.setattr(backlog_queue, "due", real)
    clock.now = NOW + 3 * HOUR
    state = await backlog.backlog_pass(CTX, _model(DONE)[0])
    assert state["result"] == {"explained": 2}
    assert [o[1] for o in await _offers()] == [2]


async def test_an_answer_about_transfers_keeps_to_them_unless_the_owner_says_more(rules_db, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _add(rules_db, ident, name="Іван Зразок", amount="7", kind="statement")
    ask, _ = _model('{"tool": "owner.ask", "args": {"question": "Что это?"}}', DONE)
    await backlog.backlog_pass(CTX, ask)
    clock.now = NOW + HOUR
    assert await _answer(rules_db, 1, "Вернул долг", clock.now, future=False) is False
    clock.now = NOW + 2 * HOUR
    await backlog.backlog_pass(CTX, ask)
    assert await _rules(rules_db) == []
    asked, = await suggestions.open_list()  # об остальных по-прежнему вопрос, чужое объяснение им не предложено
    assert (asked["kind"], asked["payload"]["similar"]["tx_ids"]) == ("question", [2, 3])
    clock.now = NOW + 3 * HOUR
    assert await _answer(rules_db, 2, "Аренда", clock.now)  # «и для следующих таких же»
    clock.now = NOW + 4 * HOUR
    await backlog.backlog_pass(CTX, ask)
    (rule, pattern, words, *_), = await _rules(rules_db)
    assert (pattern, words) == ("іван зразок", "Аренда")
    assert await _offers() == [(f"owner_rule:{rule}:3", 3, "Аренда", 1)]


async def test_a_shop_answer_without_the_mark_is_only_offered_to_its_group(rules_db, clock):  # noqa: F811
    for ident in (1, 2):
        await _add(rules_db, ident, name="Shop One")
    await _answer(rules_db, 1, "Продукты", NOW, future=False)
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    offer, = await suggestions.open_list()
    assert offer["payload"]["similar"]["tx_ids"] == [2] and await _rules(rules_db) == []


async def test_a_whole_group_answer_makes_one_rule(rules_db):
    for ident in (1, 2, 3):
        await _add(rules_db, ident, name="Shop One")
        assert await _answer(rules_db, ident, "Продукты", NOW + ident * HOUR)
    assert len(await explain_owner_rules.rules()) == 1


@pytest.mark.parametrize("name", [None, "x" * 161, "Card *1234", "GRAB* A-12345678"])
async def test_no_rule_without_a_recipient_that_can_repeat(rules_db, name):
    await _add(rules_db, 1, name=name)
    assert await _answer(rules_db, 1, "Продукты", NOW) is False and await _rules(rules_db) == []
    assert explain_questions.for_next("card", name) is None


async def test_add_rule_keeps_one_live_rule_and_revocation_is_final(rules_db):
    at = NOW
    first = await explain_answers.add_rule("Shop One", "Продукты", "out", "USD", account_id=1, source_ref="tx:1@a",
                                           answered_at=at)
    assert first and await explain_answers.add_rule("Shop One", "Продукты", "out", "USD", account_id=1,
                                                    source_ref="tx:1@a", answered_at=at) is None
    assert await explain_answers.add_rule(" shop one", "Продукты ", "out", "USD", account_id=1, source_ref="tx:2@b",
                                          answered_at=at + HOUR) is None  # тот же ответ — второго правила нет
    older = await explain_answers.add_rule("Shop One", "Подарки", "out", "USD", account_id=1, source_ref="tx:3@c",
                                           answered_at=at - HOUR)
    assert [r.id for r in await explain_owner_rules.rules()] == [first]  # более ранний ответ — только в истории
    assert await explain_owner_rules.revoke_rule(first)  # отзыв в момент NOW
    assert await explain_answers.add_rule("Shop One", "Хобби", "out", "USD", account_id=1, source_ref="tx:4@d",
                                          answered_at=at - HOUR / 2)  # дан до отзыва: только в историю
    assert await explain_owner_rules.rules() == []
    later = await explain_answers.add_rule("Shop One", "Хобби", "out", "USD", account_id=1, source_ref="tx:5@e",
                                           answered_at=NOW + timedelta(days=30))  # новый ответ после отзыва
    assert [(r.id, r.version) for r in await explain_owner_rules.rules()] == [(later, 5)]  # повтор ответа тоже занял версию в истории
    assert {r["id"]: r["state"] for r in await explain_owner_rules.rule_history()}[older] == "superseded"
    with pytest.raises(ValueError):
        await explain_answers.add_rule("Shop One", "Продукты", account_id=None, source_ref="tx:6@f", answered_at=at)
    with pytest.raises(ValueError):
        await explain_answers.add_rule("x" * 161, "Продукты", account_id=1, source_ref="tx:7@g", answered_at=at)


@pytest.mark.parametrize(("answered", "other"), [("card", "statement"), ("statement", "card")])
async def test_a_rule_of_one_kind_never_explains_another_with_the_same_name(rules_db, answered, other):
    for ident, kind in ((1, answered), (2, answered), (3, other)):
        await _add(rules_db, ident, name="Shop One", kind=kind)
    assert await _answer(rules_db, 1, "Продукты", NOW)
    rule, = await explain_owner_rules.rules()
    assert rule.op_type == answered == (await explain_owner_rules.rule_history())[0]["op_type"]
    same, alien = [(await deps_ledger.transactions(CTX.refs, tx_id=n))[0] for n in (2, 3)]
    assert (await deps_plan.rule_explanation(same))["explanation"] == "Продукты"
    assert await deps_plan.rule_explanation(alien) is None
    assert (await backlog_reads.ruled_ids(CTX.refs))["ruled"] == [1, 2]
    # общая подсказка тоже не выходит за вид операции
    assert (await backlog_answers.similar(CTX.refs, alien))["tx_ids"] == [3]
    assert all(3 not in answer.tx_ids for answer in (await backlog_answers.answers(CTX.refs)).values())
    # ответ о другом виде живёт рядом и первого не отменяет
    assert await _answer(rules_db, 3, "Возврат долга", NOW + HOUR)
    assert {(r.op_type, r.explanation) for r in await explain_owner_rules.rules()} == {(answered, "Продукты"), (other, "Возврат долга")}


async def test_a_rule_without_a_kind_works_as_before(rules_db):
    old = await explain_answers.add_rule("Shop One", "Прежнее", "out", "USD", account_id=1, source_ref="tx:9@a", answered_at=NOW)
    for ident, kind in ((1, "card"), (2, "statement"), (3, "card")):
        await _add(rules_db, ident, name="Shop One", kind=kind)
    card, transfer = [(await deps_ledger.transactions(CTX.refs, tx_id=n))[0] for n in (1, 2)]
    for tx in (card, transfer):
        assert (await deps_plan.rule_explanation(tx))["rule_id"] == old
    assert await _answer(rules_db, 3, "Без отметки", NOW + HOUR, future=False) is False
    assert [r.id for r in await explain_owner_rules.rules()] == [old]


@pytest.mark.parametrize("words", ["Продукты", "Подарки"])
async def test_a_marked_answer_replaces_the_rule_without_a_kind(rules_db, words):
    async def before(name="Shop One", account=1, direction="out", ref="tx:9@a"):
        return await explain_answers.add_rule(name, "Продукты", direction, "USD", account_id=account, source_ref=ref, answered_at=NOW)

    old = await before()
    others = {await before(name="Shop Two", ref="tx:9@b"), await before(account=2, ref="tx:9@c"), await before(direction="in", ref="tx:9@d")}
    for ident in (1, 2):
        await _add(rules_db, ident, name="Shop One")
    assert await _answer(rules_db, 1, words, NOW + HOUR)
    new, = {r.id for r in await explain_owner_rules.rules()} - others
    assert new != old and await sql(rules_db, f"SELECT archived, superseded_by FROM fin_explain_rules WHERE id = {old}") == [(1, new)]
    assert await explain_owner_rules.revoke_rule(new)
    assert {r.id for r in await explain_owner_rules.rules()} == others  # прежнее правило после отзыва не ожило
    tx, = await deps_ledger.transactions(CTX.refs, tx_id=2)
    assert await deps_plan.rule_explanation(tx) is None


async def test_no_rule_before_the_kind_can_be_stored(rules_db):
    old = await explain_answers.add_rule("Shop Two", "Прежнее", "out", "USD", account_id=1, source_ref="tx:9@a", answered_at=NOW)
    await sql(rules_db, "ALTER TABLE fin_explain_rules DROP COLUMN op_type")  # миграция 133 ещё не накатана
    await _add(rules_db, 1, name="Shop One")
    assert await _answer(rules_db, 1, "Продукты", NOW) is False
    assert [r.id for r in await explain_owner_rules.rules()] == [old]
    assert (await explain_owner_rules.rule_history())[0]["op_type"] is None


async def _rule_offers(db):
    return await sql(db, "SELECT tx_id, status, decided_by FROM financier_suggestions WHERE key LIKE 'owner\\_rule:%'"
                         " ESCAPE '\\' ORDER BY id")


async def _offered(rules_db, clock):  # noqa: F811
    await _seed_shop(rules_db, clock)
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "open")]


async def _marks(refs=None):
    """Строка предложения и то, что владелец видит рядом с ней: `seen` и отпечаток операции."""
    (offer,) = (r for r in await suggestions.open_list() if r["kind"] == "explanation")
    applied = await hidden_offers.applied_marks([offer], refs or CTX.refs)
    return offer, suggestions.content_mark(offer), applied.get(offer["id"])


async def _confirm(clock, refs=None):  # noqa: F811
    offer, seen, applied = await _marks()
    return await hidden_offers.confirm_applied(offer["id"], refs or CTX.refs, seen=seen, operation=applied or "none",
                                               now=clock.now)


@pytest.mark.parametrize("words", ["Продукты", "Продукты — овощи и фрукты"])
async def test_exact_confirmation_accepts_the_applied_offer_without_undo(rules_db, clock, monkeypatch, words):  # noqa: F811
    async def confirmed():
        return CTX.refs

    monkeypatch.setattr(open_questions.scope, "confirmed_refs", confirmed)
    await sql(rules_db, "ALTER TABLE fin_accounts ADD COLUMN source TEXT NOT NULL DEFAULT 'mono'")
    await _offered(rules_db, clock)
    assert (await _marks())[2] is None  # пока операцию не объяснили, подтверждать нечего
    await _answer(rules_db, 2, words, clock.now, future=False)
    assert await backlog.backlog_pass(CTX, _model(DONE)[0])  # проход очереди сам предложение не закрывает
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "open")]
    shown = [r for r in await open_questions.scoped_suggestions() if r["kind"] == "explanation"]
    assert shown[0]["applied"] and shown[0]["seen"]
    assert [i["applied"] for i in (await open_questions.open_questions())["items"] if i["kind"] == "explanation"] == [shown[0]["applied"]]
    with pytest.raises(suggestions.Changed):
        await open_questions.refuse(shown[0]["id"], shown[0]["seen"])
    assert await open_questions.confirm_applied(shown[0]["id"], shown[0]["seen"], shown[0]["applied"])
    assert await _rule_offers(rules_db) == [(2, "accepted", hidden_offers.APPLIED_BY)]
    assert not [r for r in await open_questions.scoped_suggestions() if r["kind"] == "explanation"]
    offer_id = (await sql(rules_db, "SELECT id FROM financier_suggestions"))[0][0]
    assert await hidden_offers.confirm_applied(offer_id, CTX.refs, seen="x", operation="y", now=clock.now) is False  # повтор
    assert len(await _rules(rules_db)) == 1 and (await _rules(rules_db))[0][3:5] == (0, 1)  # правило действует
    assert await sql(rules_db, "SELECT count(*) FROM fin_auto_journal") == [(0,)]  # проводку не отменяли
    assert await sql(rules_db, "SELECT explanation FROM fin_transactions WHERE id = 2") == [(words,)]
    assert not await suggestions.reject(offer_id)  # закрытое отказом не станет
    clock.now = NOW + 5 * HOUR
    await backlog.backlog_pass(CTX, _model(DONE)[0])  # повторный прогон: вопроса и дубля нет
    assert await _rule_offers(rules_db) == [(2, "accepted", hidden_offers.APPLIED_BY)]
    assert not await suggestions.open_list() and len(await _rules(rules_db)) == 1


async def test_confirmation_is_refused_for_other_words_or_more_detail(rules_db, clock):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 2, "Продукты и хозтовары", clock.now, future=False)  # конкретика сверх предложенного — не то же слово
    assert (await _marks())[2] is None
    with pytest.raises(suggestions.Changed):
        await _confirm(clock)
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "open")]


async def test_later_manual_explanation_invalidates_the_offer_mark(rules_db, clock, monkeypatch):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 2, "Продукты", clock.now, future=False)
    monkeypatch.setenv("FINANCE_EXPLAIN", "1")
    offer, seen, applied = await _marks()
    assert applied
    await sql(rules_db, "INSERT INTO fin_explanations (tx_id, explanation, explained_by, edited_by_owner, explained_at)"
                         " VALUES (2, 'Подарок', 'owner', true, :at)", {"at": clock.now + HOUR})
    assert (await _marks())[2] is None
    with pytest.raises(suggestions.Changed):
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied, now=clock.now)
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "open")]


@pytest.mark.parametrize("change", [
    "UPDATE fin_transactions SET counterparty_raw = 'Other Shop' WHERE id = 2",
    "UPDATE fin_transactions SET amount = -10 WHERE id = 2",
    "UPDATE fin_transactions SET at = '2026-01-06 09:01:00' WHERE id = 2",
    "UPDATE fin_transactions SET currency = 'EUR' WHERE id = 2",
    "UPDATE fin_transactions SET op_type = 'statement' WHERE id = 2",
    "UPDATE fin_transactions SET explained_at = '2026-12-19 13:00:00' WHERE id = 2",
    "UPDATE fin_transactions SET description = '' WHERE id = 2",
    "UPDATE fin_accounts SET provider_ref = 'mono:other' WHERE id = 1",
    "UPDATE fin_explain_rules SET archived = 1, revoked_at = '2026-01-01 00:00:00'",
    "UPDATE financier_suggestions SET payload = json_set(payload, '$.note', 'new')",
])
async def test_confirmation_rechecks_the_snapshot_at_the_final_update(rules_db, clock, monkeypatch, change):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 2, "Продукты", clock.now, future=False)
    offer, seen, applied = await _marks()
    real_applied = hidden_offers._applied
    read_rules = deps_plan.owner_rules

    async def with_late_change(row, refs):
        result = await real_applied(row, refs)
        assert result is not None

        async def change_after_snapshot():
            rules = await read_rules()
            await sql(rules_db, change)
            return rules

        monkeypatch.setattr(deps_plan, "owner_rules", change_after_snapshot)
        return result

    monkeypatch.setattr(hidden_offers, "_applied", with_late_change)
    with pytest.raises(suggestions.Changed):
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied, now=clock.now)
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "open")]


async def test_confirmation_is_refused_for_another_operation_scope_or_stale_marks(rules_db, clock):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 3, "Продукты", clock.now, future=False)  # другая операция
    assert (await _marks())[2] is None
    await _answer(rules_db, 2, "Продукты", clock.now, future=False)
    offer, seen, applied = await _marks()
    with pytest.raises(suggestions.Changed):  # чужой контур
        await hidden_offers.confirm_applied(offer["id"], {"mono:other"}, seen=seen, operation=applied, now=clock.now)
    with pytest.raises(suggestions.Changed):  # отпечаток предложения не тот
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen="0" * 32, operation=applied, now=clock.now)
    with pytest.raises(suggestions.Changed):  # отпечаток операции не тот
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation="0" * 32, now=clock.now)
    await sql(rules_db, "UPDATE financier_suggestions SET payload = json_set(payload, '$.note', 'new')")
    with pytest.raises(suggestions.Changed):
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied, now=clock.now)
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "open")]


async def test_confirmation_is_refused_for_a_new_rule_version_revoked_rule_or_earlier_refusal(rules_db, clock):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 2, "Продукты", clock.now, future=False)
    offer, seen, applied = await _marks()
    await sql(rules_db, "UPDATE fin_explain_rules SET version = 2")  # правило другой ревизии
    assert (await _marks())[2] is None
    with pytest.raises(suggestions.Changed):
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied, now=clock.now)
    await sql(rules_db, "UPDATE fin_explain_rules SET version = 1")
    (rule, *_), = await _rules(rules_db)
    assert await explain_owner_rules.revoke_rule(rule)  # правило отозвано после чтения
    with pytest.raises(suggestions.Changed):
        await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied, now=clock.now)
    assert await suggestions.reject(offer["id"])  # отказ владельца остаётся отказом
    assert await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied, now=clock.now) is False
    assert [(tx, status) for tx, status, _ in await _rule_offers(rules_db)] == [(2, "rejected")]


async def test_repeated_confirmation_closes_once(rules_db, clock):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 2, "Продукты", clock.now, future=False)
    offer, seen, applied = await _marks()
    results = []
    for _ in range(2):
        results.append(await hidden_offers.confirm_applied(offer["id"], CTX.refs, seen=seen, operation=applied,
                                                           now=clock.now))
    assert results == [True, False]
    assert await _rule_offers(rules_db) == [(2, "accepted", hidden_offers.APPLIED_BY)]


async def test_next_exact_match_is_explained_by_the_live_rule_once(rules_db, clock):  # noqa: F811
    await _offered(rules_db, clock)
    await _answer(rules_db, 2, "Продукты", clock.now, future=False)
    await _confirm(clock)
    await _add(rules_db, 6, name="Shop One", amount="-3", at="2026-01-10 09:00:00")
    clock.now = NOW + 6 * HOUR
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    rows = await sql(rules_db, "SELECT tx_id, count(*) FROM fin_explanations GROUP BY tx_id")
    assert all(count == 1 for _, count in rows) and 2 not in {tx for tx, _ in rows}  # по уже объяснённой записи нет
    (rule, *_), = await _rules(rules_db)
    assert await explain_owner_rules.revoke_rule(rule)
    await _add(rules_db, 7, name="Shop One", amount="-2", at="2026-01-11 09:00:00")
    clock.now = NOW + 7 * HOUR
    await backlog.backlog_pass(CTX, _model(DONE)[0])
    assert await sql(rules_db, "SELECT count(*) FROM fin_explanations WHERE tx_id = 7") == [(0,)]  # отозванное не действует


async def test_exact_rule_needs_the_same_recipient_account_direction_and_currency():
    rule = explain_rules.OwnerRule(7, "shop one", "Продукты", "out", "USD", exact=True, account_id=1)

    def tx(name, account=1, amount="-7", currency="USD"):
        return explain_rules.Tx(1, account, NOW, Decimal(amount), currency, name)

    assert explain_rules.owner_rule(tx("  Shop   ONE "), [rule]).rule == "owner_rule:7"
    for other in (tx("Shop One Plus"), tx("Shop"), tx("Shop One", account=2), tx("Shop One", amount="7"),
                  tx("Shop One", currency="EUR"), tx(None)):
        assert explain_rules.owner_rule(other, [rule]) is None
    loose = explain_rules.OwnerRule(9, "shop", "Магазин")
    assert explain_rules.owner_rule(tx("Shop One"), [loose, rule]).rule == "owner_rule:7"  # точное сильнее подстроки
    assert explain_rules.owner_rule(tx("Shop One"), [explain_rules.OwnerRule(8, "shop one", "x", exact=True)]) is None
