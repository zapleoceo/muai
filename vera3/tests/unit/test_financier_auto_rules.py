"""FIN-07 в разборе Финансиста: запись по правилу, отмена с вопросом владельцу, отказ и показ. Данные выдуманные."""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from dashboard.console.department import roles
from dashboard.console.finance import inbox_results
from dashboard.console.financier import (
    backlog,
    backlog_queue,
    backlog_reads,
    deps_plan,
    engine_role,
    suggestions,
)
from financier_support import NOW, sql
from test_finance_auto_rules import M139
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    DONE,
    _add,
    _model,
    clock,
)
from test_financier_owner_rules import (  # noqa: F401 — фикстура rules_db
    HOUR,
    _answer,
    _offers,
    rules_db,
)
from test_financier_passes import CTX
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.finance import (
    auto_journal,
    explain_owner_rules,
    explain_pass,
    explain_view,
    feed,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def auto_db(rules_db, monkeypatch, clock):  # noqa: F811
    monkeypatch.setenv("FINANCE_EXPLAIN", "on")
    monkeypatch.setattr(auto_journal, "utc_naive_now", clock)
    await sql(rules_db, "DROP TABLE fin_auto_journal")
    for statement in M139:
        await sql(rules_db, statement)
    async with rules_db() as s:
        await s.merge(Doc(kind="finance_mono", id="self", body={"accounts": {"k1": {}}}))
        await s.commit()
    return rules_db


async def _applied(db, clock, ask=None):  # noqa: F811
    """Ответ «и для следующих» на операцию 1, затем новая операция 2 того же магазина."""
    await _add(db, 1, name="Shop One", at="2026-01-05 09:00:00")
    await _answer(db, 1, "Продукты", NOW)
    await _add(db, 2, name="Shop One", at="2026-12-19 10:30:00")
    clock.now = NOW + 60 * HOUR
    return await backlog.backlog_pass(CTX, ask)


async def test_new_operation_is_written_without_offer_or_question(auto_db, clock):  # noqa: F811
    ask, calls = _model(DONE)
    await _applied(auto_db, clock, ask)
    assert (await explain_view.explanation_of(2))["explained_by"] == "owner_rule"
    assert await suggestions.open_list() == [] and not calls


async def test_switched_off_explanations_leave_the_offer(auto_db, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")
    await _applied(auto_db, clock)
    assert await explain_view.explanation_of(2) is None
    assert [offer[1] for offer in await _offers()] == [2]


async def test_undone_operation_returns_to_the_owner_as_a_question(auto_db, clock):  # noqa: F811
    ask, calls = _model(DONE)
    state = await _applied(auto_db, clock, ask)
    clock.now += HOUR
    assert await auto_journal.undo(2)
    progress = await backlog_queue.progress(CTX.refs, state["rules_version"], clock.now)
    assert progress["reasons"] == {"undone": 1}
    clock.now += HOUR
    assert (await backlog.backlog_pass(CTX, ask))["result"] == {"undone": 1}
    row, = await suggestions.open_list()
    assert (row["kind"], row["tx_id"], row["payload"]["source"]) == ("question", 2, "undone")
    assert "Shop One" in row["payload"]["question"] and not calls
    progress = await backlog_queue.progress(CTX.refs, state["rules_version"], clock.now)
    assert (progress["done"], progress["asked"], progress["left"]) == (1, 1, 0)
    clock.now += HOUR
    await backlog.backlog_pass(CTX, ask)  # повтор: вопрос тот же, правило не вернулось
    assert [r["id"] for r in await suggestions.open_list()] == [row["id"]]
    assert await explain_view.explanation_of(2) is None


async def test_refusing_an_offer_withdraws_what_the_worker_wrote_meanwhile(auto_db, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FINANCE_EXPLAIN", "off")
    await _applied(auto_db, clock)
    offer, = await suggestions.open_list()
    assert await explain_pass.apply_rules_to(2, CTX.refs)  # проход F5 успел раньше решения
    assert await suggestions.reject(offer["id"])
    assert await explain_view.explanation_of(2) is None
    assert await explain_pass.apply_rules_to(2, CTX.refs) is False


async def test_conflicting_rules_do_not_hide_the_operation(auto_db, clock):  # noqa: F811
    refs = {*CTX.refs, "mono:k2", "mono:k3"}
    await sql(auto_db, "INSERT INTO fin_accounts (id, name, currency, provider_ref) VALUES (3, 'Третья', 'USD', 'mono:k3')")
    for ident in (1, 2, 3):
        await _add(auto_db, ident, name="Shop One")
        await sql(auto_db, "UPDATE fin_transactions SET account_id = :i WHERE id = :i", {"i": ident})
    await _answer(auto_db, 1, "Продукты", NOW)
    assert await backlog_reads.unexplained(refs) == set()  # правило действует на любой свой счёт
    await _answer(auto_db, 2, "Подарки", NOW + timedelta(minutes=1))
    assert await backlog_reads.unexplained(refs) == {3}  # ответы разные: операция ждёт вопроса
    tx = (await backlog_reads.operations(refs, named=True, only=[3]))[0]
    assert await deps_plan.rule_explanation(tx) is None


async def test_feed_tells_which_rule_wrote_and_how_wide_it_is(auto_db, clock):  # noqa: F811
    await _applied(auto_db, clock)
    await sql(auto_db, "ALTER TABLE fin_accounts ADD COLUMN source TEXT")
    rule, = await explain_owner_rules.rules()
    shown = await feed.named(CTX.refs, {1, 2})
    assert shown[1]["auto_rule"] is None
    assert (shown[2]["explained_by"], shown[2]["auto_rule"]) == ("owner_rule", {"id": rule.id, "narrowed": False, "count": 1})


async def test_inbox_names_the_owner_rule(auto_db, clock, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FINANCIER", "off")
    await _applied(auto_db, clock)
    item = SimpleNamespace(id=5, tx_id=2, source_kind="transaction", reaction="to_finance", summary="x")
    assert await inbox_results.results([item], {2: {}}, CTX.refs) == {5: "Ваше правило — Продукты"}


async def test_engine_asks_about_an_undone_operation_without_the_model(auto_db, clock):  # noqa: F811
    await _applied(auto_db, clock)
    await auto_journal.undo(2)
    done = await engine_role._begin({"tx_id": 2, "backlog": True}, CTX)  # операция ждала модели, когда её отменили
    assert isinstance(done, roles.Done)
    await done.effect()
    row, = await suggestions.open_list()
    assert (row["kind"], row["payload"]["source"]) == ("question", "undone")


async def test_operation_withdrawn_by_a_revocation_becomes_a_question(auto_db, clock):  # noqa: F811
    await sql(auto_db, "UPDATE fin_accounts SET provider_ref = 'mono:k2' WHERE id = 2")
    refs = {*CTX.refs, "mono:k2"}
    ctx = replace(CTX, refs=refs)
    await _add(auto_db, 1, name="Shop One", at="2026-01-05 09:00:00")
    await _add(auto_db, 3, name="Shop One", at="2026-01-05 10:00:00")
    await sql(auto_db, "UPDATE fin_transactions SET account_id = 2 WHERE id = 3")
    await _answer(auto_db, 1, "Продукты", NOW)
    await _answer(auto_db, 3, "Продукты", NOW + timedelta(minutes=1))
    await _add(auto_db, 2, name="Shop One", at="2026-12-19 10:30:00")
    clock.now = NOW + 60 * HOUR
    await backlog.backlog_pass(ctx)
    rule = (await explain_view.explanation_of(2))["rule"]
    clock.now += HOUR
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(explain_owner_rules, "utc_naive_now", clock)
        assert await explain_owner_rules.revoke_rule(int(rule.partition(":")[2]))
    for _ in range(2):
        clock.now += HOUR
        await backlog.backlog_pass(ctx)
    assert await explain_view.explanation_of(2) is None
    assert [(r["kind"], r["tx_id"], r["payload"]["source"]) for r in await suggestions.open_list() if r["tx_id"] == 2] == [
        ("question", 2, "undone")]


async def test_half_of_an_own_transfer_only_gets_the_offer_of_the_rule(auto_db, clock):  # noqa: F811
    await _add(auto_db, 1, name="Shop One", at="2026-01-05 09:00:00")
    await _answer(auto_db, 1, "Продукты", NOW)
    await _add(auto_db, 2, name="Shop One", at="2026-12-19 10:30:00")
    await _add(auto_db, 3, name="Зачисление", amount="7", at="2026-12-19 10:31:00")
    await sql(auto_db, "UPDATE fin_accounts SET provider_ref = 'mono:k2' WHERE id = 2")
    await sql(auto_db, "UPDATE fin_transactions SET account_id = 2 WHERE id = 3")
    clock.now = NOW + 60 * HOUR
    await backlog.backlog_pass(replace(CTX, refs={*CTX.refs, "mono:k2"}))
    assert await explain_view.explanation_of(2) is None
    assert [offer[1] for offer in await _offers()] == [2]


async def test_late_half_of_a_transfer_takes_the_text_of_the_rule_back(auto_db, clock):  # noqa: F811
    await sql(auto_db, "UPDATE fin_accounts SET provider_ref = 'mono:k2' WHERE id = 2")
    ctx = replace(CTX, refs={*CTX.refs, "mono:k2"})
    await _add(auto_db, 1, name="Shop One", at="2026-01-05 09:00:00")
    await _answer(auto_db, 1, "Продукты", NOW)
    await _add(auto_db, 2, name="Shop One", at="2026-12-19 10:30:00")
    clock.now = NOW + 60 * HOUR
    await backlog.backlog_pass(ctx)
    assert (await explain_view.explanation_of(2))["explained_by"] == "owner_rule"
    await _add(auto_db, 3, name="Зачисление", amount="7", at="2026-12-19 10:31:00")
    await sql(auto_db, "UPDATE fin_transactions SET account_id = 2 WHERE id = 3")
    for _ in range(3):
        clock.now += HOUR
        await backlog.backlog_pass(ctx)
        assert await explain_view.explanation_of(2) is None
    assert [offer[1] for offer in await _offers()] == [2]
    assert [r["action"] for r in await auto_journal.entries(ctx.refs)] == ["rolled_back", "applied"]
