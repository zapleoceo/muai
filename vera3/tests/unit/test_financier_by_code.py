"""FIN-14: код решает сам переводы между своими счетами, платы банку и покупки по карте Bybit. Данные выдуманные."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
import pytest_asyncio
from dashboard.console.department import roles
from dashboard.console.finance import own_transfers
from dashboard.console.financier import (
    engine_role,
    review_assess,
    review_propose,
    suggestions,
)
from financier_support import NOW, sql
from test_financier_auto_rules import auto_db  # noqa: F401 — фикстура
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    DONE,
    _add,
    _asked,
    _model,
    _run,
    clock,
)
from test_financier_owner_rules import rules_db  # noqa: F401 — фикстура
from test_financier_passes import CTX as ONE
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.finance import (
    auto_journal,
    explain_answers,
    explain_view,
    explain_write,
    feed,
)

pytestmark = pytest.mark.asyncio
CTX = replace(ONE, refs={"mono:k1", "mono:k2", "bybit:S"})
DAY = "2026-12-19"
FEE = "Пеня за кредитом"


@pytest_asyncio.fixture
async def code_db(auto_db, clock):  # noqa: F811
    await sql(auto_db, "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TIMESTAMP NOT NULL)")
    await sql(auto_db, "INSERT INTO schema_migrations VALUES ('139_fin_auto_journal', '2026-12-18 00:00:00.000000')")
    await sql(auto_db, "ALTER TABLE fin_accounts ADD COLUMN source TEXT")
    await sql(auto_db, "INSERT INTO fin_accounts (id, name, currency, provider_ref) VALUES (7, 'Bybit', 'USD', 'bybit:S')")
    async with auto_db() as s:
        await s.merge(Doc(kind="finance_mono", id="self", body={"accounts": {"k1": {}, "k2": {}}}))
        await s.merge(Doc(kind="finance_bybit", id="S", body={"last_sync": "2026-12-19T00:00:00"}))
        await s.commit()
    clock.now = NOW + timedelta(days=3)
    return auto_db


async def _op(db, ident, amount, account=1, at="09:00:00", *, name="Shop", kind="statement", currency="USD", day=DAY):
    await _add(db, ident, name=name, amount=amount, at=f"{day} {at}", kind=kind)
    await sql(db, "UPDATE fin_transactions SET account_id = :a, currency = :c WHERE id = :i",
              {"a": account, "c": currency, "i": ident})


async def _half(db, ident, amount, account=1, at="09:00:00", *, said=None, **more):
    """Половина перевода себе: имени нет, так её называет банк."""
    await _op(db, ident, amount, account, at, name="", **more)
    words = said or ("Переказ на картку" if amount.startswith("-") else "З білої картки")
    await sql(db, "UPDATE fin_transactions SET description = :d WHERE id = :i", {"d": words, "i": ident})


async def _written(*ids):
    return [found and found["explained_by"] for found in [await explain_view.explanation_of(i) for i in ids]]


async def _pass(clock, ask=None):  # noqa: F811
    clock.now += timedelta(hours=1)
    return await _run(CTX, ask)


async def test_the_only_pair_is_written_for_both_halves(code_db, clock):  # noqa: F811
    ask, calls = _model(DONE)
    await _half(code_db, 1, "-100")
    await _half(code_db, 2, "100", 2, "09:01:00")
    await _pass(clock, ask)
    assert await _written(1, 2) == ["code", "code"]
    assert (await explain_view.explanation_of(1))["linked_tx_id"] == 2
    assert await suggestions.open_list() == [] and not calls
    assert [(r["tx_id"], r["action"]) for r in await auto_journal.entries(CTX.refs)] == [(2, "applied"), (1, "applied")]
    shown = (await feed.named(CTX.refs, {1}))[1]
    assert (shown["explained_by"], shown["auto_rule"]) == ("code", {"id": None, "narrowed": True, "pair": "transfer:1:2"})


@pytest.mark.parametrize("bank", [True, False])
async def test_a_pair_explained_by_a_rule_stays_one_transfer(code_db, clock, bank):  # noqa: F811
    """Слова правила разбор снимает и спрашивает владельца, а в истории пара всё время остаётся одним переводом."""
    if bank:
        await _half(code_db, 1, "-100")
        await _half(code_db, 2, "100", 2, "09:01:00")
    else:
        await _op(code_db, 1, "-100", name="Card One")
        await _op(code_db, 2, "100", 2, "09:01:00", name="Card Two")
    await sql(code_db, "ALTER TABLE fin_transactions ADD COLUMN external_hash TEXT")
    await sql(code_db, "UPDATE fin_transactions SET external_hash = 'mono:' || id")
    await sql(code_db, "INSERT INTO fin_explanations (tx_id, explanation, explained_by, rule, explained_at)"
                       " SELECT id, :said, 'owner_rule', 'owner_rule:5', '2026-12-19 12:00:00.000000' FROM fin_transactions",
              {"said": feed.TO_SELF})

    async def kinds():
        rows = [{"id": n, "kind": kind, "account": f"k{n}", "account_id": f"k{n}", "currency": "USD", "amount": "100"}
                for n, kind in ((1, "expense"), (2, "income"))]
        found = await sql(code_db, "SELECT amount, counterparty_raw, description FROM fin_transactions ORDER BY id")
        legs = [own_transfers.Leg(row, f"mono:{row['id']}", {"at": 1766134800 + 60 * row["id"], "amount": str(amount),
                                                             "counterparty": name, "description": said})
                for row, (amount, name, said) in zip(rows, found, strict=True)]
        return [row["kind"] for row in await own_transfers.fold(rows, legs)]
    assert await kinds() == ["transfer"]
    await _pass(clock)
    await _pass(clock)
    assert await kinds() == ["transfer"]
    assert await _written(1, 2) == [None, None]  # слова правила сняты
    assert await suggestions.open_list() == [] and await _asked(CTX.refs) == [1, 2]
    await feed.classify(CTX.refs, 1, feed.TO_SELF)
    assert await kinds() == ["transfer"]


@pytest.mark.parametrize(("halves", "why"), [
    ([("-100", 1, "09:00:00", "USD"), ("100", 2, "09:01:00", "EUR")], "разные валюты"),
    ([("-100", 1, "09:00:00", "USD"), ("99", 2, "09:01:00", "USD")], "комиссия"),
    ([("-100", 1, "09:00:00", "USD"), ("100", 2, "09:01:00", "USD"), ("-100", 1, "18:00:00", "USD")], "та же сумма в тот же день"),
    ([("-100", 1, "09:00:00", "USD"), ("100", 2, "09:01:00", "USD"), ("-100", 1, "18:00:00", "USD"),
      ("100", 2, "18:01:00", "USD")], "два перевода за день"),
    ([("-100", 1, "09:00:00", "USD"), ("100", 9, "09:01:00", "USD")], "чужой счёт"),
])
async def test_a_doubtful_pair_is_never_written(code_db, clock, halves, why):  # noqa: F811
    await sql(code_db, "INSERT INTO fin_accounts (id, name, currency, provider_ref) VALUES (9, 'Чужая', 'USD', 'mono:other')")
    for ident, (amount, account, at, currency) in enumerate(halves, 1):
        await _half(code_db, ident, amount, account, at, currency=currency)
    await _pass(clock)
    assert await _written(*range(1, len(halves) + 1)) == [None] * len(halves), why


@pytest.mark.parametrize(("out", "into"), [
    ({"name": "Аптека", "said": "Аптека"}, {"name": "Другой Человек", "said": "Від: Другой Человек"}),
    ({"name": "Аптека", "said": "Аптека"}, {}),
    ({}, {"name": "Другой Человек", "said": "Від: Другой Человек"}),
    ({"kind": "card"}, {}),
    ({"said": "Переказ на картку Другой Человек"}, {}),
    ({}, {"said": "З картки Другого"}),
    ({"said": "-"}, {"said": "-"}),
])
async def test_a_shop_or_another_person_leaves_the_question(code_db, clock, out, into):  # noqa: F811
    for ident, amount, account, at, half in ((1, "-130", 1, "09:00:00", out), (2, "130", 2, "09:04:00", into)):
        half = dict(half)
        name = half.pop("name", "")
        await _half(code_db, ident, amount, account, at, **half)
        await sql(code_db, "UPDATE fin_transactions SET counterparty_raw = :n WHERE id = :i", {"n": name, "i": ident})
    await _pass(clock)
    assert await _written(1, 2) == [None, None]
    assert [r["key"] for r in await suggestions.open_list()] == ["transfer:1:2"]


async def test_nothing_before_the_migration_is_touched(code_db, clock):  # noqa: F811
    await _half(code_db, 1, "-100", at="23:59:00", day="2026-12-17")
    await _half(code_db, 2, "100", 2, "00:00:30", day="2026-12-18")  # вторая половина уже после наката
    await _op(code_db, 3, "-9", 7, kind="card", day="2026-12-17")
    await _pass(clock)
    assert await _written(1, 2, 3) == [None] * 3
    assert [r["key"] for r in await suggestions.open_list() if r["kind"] == "explanation"] == ["transfer:1:2"]


async def test_switched_off_explanations_leave_the_offer(code_db, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")
    await _half(code_db, 1, "-100")
    await _half(code_db, 2, "100", 2)
    await _pass(clock)
    assert await _written(1, 2) == [None, None]
    assert [r["key"] for r in await suggestions.open_list()] == ["transfer:1:2"]


async def test_undoing_one_half_undoes_both_for_good(code_db, clock):  # noqa: F811
    await _half(code_db, 1, "-100")
    await _half(code_db, 2, "100", 2)
    await _pass(clock)
    clock.now += timedelta(hours=1)
    assert (await auto_journal.undo(2))["rule"] == "transfer:1:2"
    assert await _written(1, 2) == [None, None]
    for _ in range(2):
        await _pass(clock)
    assert await _written(1, 2) == [None, None]
    offer, = await suggestions.open_list()  # прежнее предложение вернулось
    assert offer["key"] == "transfer:1:2"
    clock.now += timedelta(hours=1)
    assert await suggestions.reject(offer["id"])
    for _ in range(2):
        await _pass(clock)
    assert await _written(1, 2) == [None, None]
    assert await suggestions.open_list() == [] and await _asked(CTX.refs) == [1, 2]


async def test_bank_charge_is_written_and_undone_becomes_a_question(code_db, clock):  # noqa: F811
    ask, calls = _model(DONE)
    await _op(code_db, 1, "-3", name=FEE)
    await _pass(clock, ask)
    assert await _written(1) == ["code"] and await suggestions.open_list() == []
    clock.now += timedelta(hours=1)
    assert await auto_journal.undo(1)
    for _ in range(2):
        await _pass(clock, ask)
    assert await suggestions.open_list() == [] and await _asked(CTX.refs) == [1] and await _written(1) == [None]
    assert not calls


async def test_refused_bank_offer_is_stronger_than_code(code_db, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")
    await _op(code_db, 1, "-3", name=FEE)
    await _pass(clock)
    offer, = await suggestions.open_list()
    monkeypatch.setenv("FINANCE_EXPLAIN", "on")
    assert await suggestions.reject(offer["id"])
    await _op(code_db, 2, "-4", name=FEE)
    await _pass(clock)
    assert await _written(1, 2) == [None, None]


async def test_refusing_an_offer_withdraws_what_code_wrote_meanwhile(code_db, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")
    await _half(code_db, 1, "-100")
    await _half(code_db, 2, "100", 2)
    await _pass(clock)
    offer, = await suggestions.open_list()
    assert await explain_write.write_code([1, 2], "Перевод", "transfer:1:2", CTX.refs, "transfer:1:2")
    assert await suggestions.reject(offer["id"])
    assert await _written(1, 2) == [None, None]


async def test_only_named_bybit_card_purchases_are_written(code_db, clock):  # noqa: F811
    ask, calls = _model(DONE)
    await _op(code_db, 1, "-9", 7, kind="card", name="Shop One")
    await _op(code_db, 2, "9.5", 7, kind="card", name="Shop Two")  # возврат
    await _op(code_db, 3, "-8", 1, kind="card", name="Shop Three")  # не Bybit
    await _op(code_db, 4, "-7", 7, name="Shop Four")  # не покупка по карте
    await _op(code_db, 5, "-6", 7, kind="card", name="*1234")  # магазин не назван
    await _op(code_db, 6, "-5", name="Shop, проценты по кредиту")  # не слова банка целиком
    await _pass(clock, ask)
    assert await _written(1, 2, 3, 4, 5, 6) == ["code", *[None] * 5]
    assert (await explain_view.explanation_of(1))["explanation"] == "Покупка: Shop One"
    assert len(calls) == 5


async def test_engine_writes_without_the_model(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "-9", 7, kind="card", name="Shop One")
    clock.now += timedelta(hours=1)
    done = await engine_role._begin({"tx_id": 1, "backlog": False}, CTX)
    assert isinstance(done, roles.Done) and await _written(1) == [None]
    await done.effect()
    assert await _written(1) == ["code"]


async def test_owner_decision_during_the_review_wins(code_db, clock):  # noqa: F811
    await _op(code_db, 1, "-9", 7, kind="card", name="Shop One")
    tx = await engine_role._operation(CTX, 1)
    found = await review_assess.assess(tx, CTX)
    await explain_answers.owner_edit(1, "Подарок")
    with pytest.raises(RuntimeError):
        await review_propose.propose(tx, found)
    assert await _written(1) == ["owner"]


async def test_record_of_the_financier_can_be_undone_from_the_feed_and_yields_to_the_owner(code_db):
    """Запись модели видна в ленте с отменой, а ответ владельца сильнее её и при включённой самостоятельной записи."""
    await _op(code_db, 1, -5)
    async with code_db() as s:
        assert await explain_write.write_agent(s, 1, "expense", "Еда", CTX.refs)
        await s.commit()
    shown = (await feed.named(CTX.refs, {1}))[1]
    assert (shown["explained_by"], shown["auto_rule"]) == ("agent", {"id": None, "narrowed": True, "pair": None})
    await feed.classify(CTX.refs, 1, "Подарок", future=False)
    shown = (await feed.named(CTX.refs, {1}))[1]
    assert (shown["explained_by"], shown["explanation"]) == ("owner", "Подарок")
