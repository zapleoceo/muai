"""Решение по операции Poster через MCP: от токена агента до документа решений. Данные вымышленные."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import test_finance_poster as kit
import test_pult_mcp as pult
from dashboard.console.finance import ledger, poster, poster_review, poster_sync
from dashboard.console.studio_team import state as st
from sqlalchemy import text
from test_mcp_auth import CODEX_TOKEN
from vera_shared.db.engine import get_session
from vera_shared.finance import deposit_repo

pytestmark = pytest.mark.asyncio
server, cafe = kit.server, kit.cafe
signed, dashboard = pult.signed, pult.dashboard
READ, DECIDE = "GET finance/poster/review/{ident}", "POST finance/poster/review"
ID = f"deposit:{kit.TOPUP}-3"
CLIENT = httpx.AsyncClient


class Agent:
    """Каждый вызов приходит своим подключением, как у настоящего агента."""

    async def raw(self, op="", **args):
        async with pult._open_client() as client:
            return await pult._tool(client, op, **args)

    async def call(self, op="", **args):
        return (await self.raw(op, **args))["structuredContent"]

    async def read(self, ident=ID):
        return await self.call(READ, path={"ident": ident})

    async def decide(self, mine, seen, ident=ID):
        return await self.call(DECIDE, body={"id": ident, "seen": seen, "mine": mine})


@pytest_asyncio.fixture
async def agent(sqlite_db, cafe, dashboard, monkeypatch):
    monkeypatch.setattr(ledger, "today", lambda: date(2026, 1, 20))
    # Подменный ответ Poster нужен только самому чтению Poster, а не клиенту MCP.
    monkeypatch.setattr(poster, "httpx", SimpleNamespace(**{**vars(httpx), "AsyncClient": httpx.AsyncClient}))
    monkeypatch.setattr(httpx, "AsyncClient", CLIENT)
    await poster_sync.tick()
    return Agent()


async def saved():
    return await poster_review.load(poster.account_scope())


async def ledger_rows():
    """Всё, что записано в базу, кроме самого документа решений."""
    async with get_session() as s:
        tables = [t for t in (await s.scalars(text("SELECT name FROM sqlite_master WHERE type = 'table'"))) if t.startswith("fin_")]
        counts = {t: await s.scalar(text(f"SELECT count(*) FROM {t}")) for t in tables}
        kinds = (await s.execute(text("SELECT kind, count(*) FROM console_studio_items WHERE kind != :own GROUP BY kind ORDER BY kind"),
                                 {"own": poster_review.STORE})).all()
    return counts, [tuple(k) for k in kinds]


async def test_catalog_describes_both_operations(agent):
    found = await agent.call(name="pult_catalog", search="poster")
    assert found["operations"] == [READ, DECIDE]
    body = (await agent.call(DECIDE, name="pult_catalog"))["body"]
    assert set(body["properties"]) == {"id", "seen", "mine", "purpose"}
    assert body["properties"]["purpose"]["enum"] == ["own_transfer", "external_reimbursement", "dividend"]
    assert body["properties"]["purpose"]["default"] == "own_transfer"


async def test_yes_no_and_reopen_are_read_back_and_touch_nothing_else(agent, cafe):
    before, facts, calls = await ledger_rows(), {k: dict(v) for k, v in cafe.rows.items()}, len(cafe.calls)
    first = row = (await agent.read())["data"]
    assert (row["id"], row["signed_amount"], row["source_state"], row["review"], row["decision"]) == (
        ID, "9", "charged", "pending", None)
    for mine, review, owner in ((True, "decided", "self"), (False, "decided", "unknown")):
        answered = (await agent.decide(mine, row["seen"]))["data"]
        assert (answered["review"], answered["account_owner"], answered["decision"]["mine"]) == (review, owner, mine)
        assert (await agent.read())["data"] == answered
        assert answered["decision"]["by"] == "agent:claude"
        row = answered
    reopened = (await agent.decide(None, row["seen"]))["data"]
    assert reopened == (await agent.read())["data"] == {**first, "seen": reopened["seen"]}
    assert (await saved())["decisions"] == {}
    assert await ledger_rows() == before and cafe.rows == facts and len(cafe.calls) == calls


async def test_sign_is_the_one_of_the_source(agent):
    row = (await agent.read(f"deposit:{kit.DIVIDEND}-6"))["data"]
    assert (row["amount"], row["sign"], row["signed_amount"]) == ("6", "", "6")


async def test_repeat_writes_nothing(agent):
    seen = (await agent.read())["data"]["seen"]
    await agent.decide(None, seen)
    assert "decisions" not in await saved()
    first = await agent.decide(True, seen)
    doc = await saved()
    assert await agent.decide(True, seen) == first
    assert await saved() == doc


@pytest.mark.parametrize(("change", "status"), [
    ({"ident": f"deposit:{kit.TOPUP}-999"}, 404), ({"ident": "deposit:deposit_charge-11"}, 404), ({"ident": "3"}, 404),
    ({"seen": "0" * 64}, 409), ({"seen": ""}, 409)])
async def test_wrong_or_stale_decision_is_refused(agent, change, status):
    seen = (await agent.read())["data"]["seen"]
    doc = await saved()
    refused = await agent.decide(**{"mine": True, "seen": seen, **change})
    assert (refused["ok"], refused["status"]) == (False, status)
    assert await saved() == doc


async def test_changed_operation_needs_a_new_answer(agent, cafe):
    seen = (await agent.read())["data"]["seen"]
    await agent.decide(True, seen)
    cafe.flows["70"][2]["amount"] = "1900"
    await poster_sync.tick()
    row = (await agent.read())["data"]
    assert (row["signed_amount"], row["review"], row["decision"]) == ("19", "pending", None)
    assert (await agent.decide(True, seen))["status"] == 409
    assert (await agent.read())["data"] == row


@pytest.mark.parametrize("late", [True, None])
async def test_late_agent_does_not_overwrite_the_owner(agent, late):
    pending = (await agent.read())["data"]["seen"]
    if late is None:
        pending = (await agent.decide(True, pending))["data"]["seen"]
    await kit.decide(kit.TOPUP, "3", False)
    doc = await saved()
    assert (await agent.decide(late, pending))["status"] == 409
    assert await saved() == doc
    assert (await agent.decide(False, pending))["ok"]  # тот же ответ: писать нечего
    assert await saved() == doc
    fresh = (await agent.read())["data"]
    assert fresh["decision"]["by"] == "owner"
    assert (await agent.decide(True, fresh["seen"]))["data"]["decision"]["by"] == "agent:claude"


async def test_answer_given_before_a_reopening_is_not_revived(agent):
    pending = (await agent.read())["data"]["seen"]
    answered = (await agent.decide(True, pending))["data"]["seen"]
    reopened = (await agent.decide(None, answered))["data"]["seen"]
    doc = await saved()
    assert len({pending, answered, reopened}) == 3
    assert (await agent.decide(True, pending))["status"] == 409
    assert (await agent.decide(None, answered))["ok"]  # повтор возврата
    assert await saved() == doc


async def test_operation_gone_while_the_answer_is_being_saved(agent, cafe, monkeypatch):
    seen, take = (await agent.read())["data"]["seen"], deposit_repo.locked

    async def changed(session, ident):
        cafe.rows["poster:" + poster.account_scope(), kit.TOPUP, "3"]["raw"]["state"] = "missing"
        return await take(session, ident)

    monkeypatch.setattr(deposit_repo, "locked", changed)
    assert (await agent.decide(True, seen))["status"] == 409
    assert "decisions" not in await saved()


@pytest.mark.parametrize("answered", [None, False])
@pytest.mark.parametrize("mine", [True, False, None])
async def test_operation_gone_from_the_source_is_not_decided(agent, cafe, answered, mine):
    seen = (await agent.read())["data"]["seen"]
    if answered is not None:
        await kit.decide(kit.TOPUP, "3", answered)
        seen = (await agent.read())["data"]["seen"]
    doc = await saved()
    cafe.rows["poster:" + poster.account_scope(), kit.TOPUP, "3"]["raw"]["state"] = "missing"
    row = (await agent.read())["data"]
    assert (row["source_state"], row["seen"] != seen) == ("missing", True)
    assert [(await agent.decide(mine, s))["status"] for s in (seen, row["seen"])] == [409, 409]
    assert await saved() == doc


async def test_operation_of_another_client_is_not_found(agent, monkeypatch):
    seen = (await agent.read())["data"]["seen"]
    monkeypatch.setenv("VERA_POSTER_CLIENT_ID", "777")
    assert [(await agent.read())["status"], (await agent.decide(True, seen))["status"]] == [404, 404]
    assert await saved() == {}


async def test_only_permitted_clients_reach_it(agent):
    for token, hub in ((CODEX_TOKEN, ""), (CODEX_TOKEN + "h", ""), (CODEX_TOKEN + "h", "codex"), (pult.ROOM_CLAUDE, "dot")):
        refused = await agent.raw(READ, token=token, hub=hub, path={"ident": ID})
        assert refused["isError"]


async def test_decision_of_the_owner_is_told_from_an_agent(sqlite_db, cafe):
    await poster_sync.tick()
    row = await kit.decide(kit.TOPUP, "3", True)
    assert row["decision"]["by"] == "owner"
    doc = await saved()
    doc["decisions"] = {k: {f: v for f, v in d.items() if f not in ("by", "purpose")} for k, d in doc["decisions"].items()}
    await st.edit(poster_review.STORE, poster.account_scope(), doc["rev"], doc)  # так записаны прежние решения
    old = await saved()
    answer = (await kit.poster_overview.one(row["id"]))["decision"]
    assert (answer["by"], answer["purpose"]) == ("owner", "own_transfer")
    await kit.decide(kit.TOPUP, "3", True)
    assert await saved() == old


async def test_dividend_purpose_is_separate_from_ownership_and_does_not_post_income(agent, cafe):
    ident = f"deposit:{kit.DIVIDEND}-6"
    before = await ledger_rows()
    row = (await agent.read(ident))["data"]
    other = (await agent.read(ID))["data"]
    # A token belongs to one exact operation, not a batch of owner-owned payouts.
    assert (await agent.call(DECIDE, body={"id": ident, "seen": other["seen"],
                                         "mine": True, "purpose": "dividend"}))["status"] == 409
    owned = (await agent.decide(True, row["seen"], ident))["data"]
    assert not owned["dividend_forecast_confirmed"]
    stale = await agent.call(DECIDE, body={"id": ident, "seen": row["seen"], "mine": True, "purpose": "dividend"})
    assert stale["status"] == 409
    confirmed = (await agent.call(DECIDE, body={"id": ident, "seen": owned["seen"],
                                               "mine": True, "purpose": "dividend"}))["data"]
    assert confirmed["dividend_forecast_confirmed"] and not confirmed["dividend_confirmation_available"]
    assert confirmed["decision"]["purpose"] == "dividend"
    assert confirmed["poster_direction"] == owned["poster_direction"] == "unknown"
    assert confirmed["status"] == owned["status"] == "reference"
    assert (await agent.read(ident))["data"] == confirmed
    assert await ledger_rows() == before
    topup = (await agent.read())["data"]
    assert (await agent.call(DECIDE, body={"id": ID, "seen": topup["seen"],
                                         "mine": True, "purpose": "dividend"}))["status"] == 422
    assert (await agent.call(DECIDE, body={"id": ident, "seen": confirmed["seen"],
                                         "mine": False, "purpose": "dividend"}))["status"] == 422
    reopened = (await agent.decide(None, confirmed["seen"], ident))["data"]
    assert not reopened["dividend_forecast_confirmed"]
    assert await ledger_rows() == before
    row = next(value for (scope, op, number), value in cafe.rows.items()
               if op == kit.DIVIDEND and number == "6")
    fresh = (await agent.read(ident))["data"]
    await agent.call(DECIDE, body={"id": ident, "seen": fresh["seen"], "mine": True, "purpose": "dividend"})
    row["amount"] = Decimal("7")
    changed = (await agent.read(ident))["data"]
    assert changed["decision"] is None and not changed["dividend_forecast_confirmed"]
