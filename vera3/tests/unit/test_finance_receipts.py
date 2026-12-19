"""D3 шаг 1: привязка чеков из event_money к операциям (оценка, решение, флаг, запись, откат)."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from vera_shared.finance import receipts as r

AT = datetime(2026, 12, 10, 12, 0)


def tx(**kw):
    base = {"id": 1, "at": AT, "amount": Decimal("-25.00"), "currency": "USD", "counterparty": "Hetzner Online"}
    return r.Tx(**{**base, **kw})


def cand(event_id=10, origin="attachment", dt=0.0, text="Invoice Hetzner 25 USD"):
    return r.Cand(event_id, AT + timedelta(days=dt), origin, "gmail", text)


def test_score_requires_time_window_and_rewards_signals():
    assert r.score(tx(), cand(dt=4)) is None                         # вне окна
    strong = r.score(tx(), cand())
    weak = r.score(tx(), cand(origin="text", dt=2.5, text="2 beers 25 USD"))
    assert strong >= 0.95
    assert weak < strong
    assert r.score(tx(counterparty=""), cand(text="x")) < strong     # без контрагента ниже


def test_no_auto_link_without_independent_id_even_for_strong_attachment():
    """Сумма + валюта + дата + вложение без идентификатора и контрагента — только предложение."""
    d = r.decide(tx(confirmed=True, counterparty=""), [cand(10, text="Invoice 25 USD")])
    assert d.auto is None and [c.event_id for c, _ in d.review] == [10]
    d = r.decide(tx(confirmed=True), [cand(10)])           # даже при совпавшем контрагенте
    assert d.auto is None and d.review


def test_two_identical_operations_one_receipt_both_go_to_review():
    t1, t2 = tx(id=1, confirmed=True), tx(id=2, confirmed=True)
    receipt = cand(10)
    for t in (t1, t2):
        d = r.decide(t, [receipt])
        assert d.auto is None and [c.event_id for c, _ in d.review] == [10]


def test_confirmed_account_and_independent_id_link_automatically():
    t = tx(confirmed=True, ids=("ab12cd34ef56",))
    d = r.decide(t, [cand(10, text="Receipt ref AB12CD34EF56 total 25 USD"), cand(11)])
    assert d.auto and d.auto[0].event_id == 10 and d.auto[1] == 1.0 and d.review == []
    assert r.decide(tx(confirmed=False, ids=("ab12cd34ef56",)), [cand(10, text="AB12CD34EF56")]).auto is None
    assert r.decide(tx(confirmed=True, ids=("ab12cd34ef56",)), [cand(10, text="no ref")]).auto is None


def test_receipt_already_claimed_by_another_operation_is_only_suggested():
    t = tx(confirmed=True, ids=("ab12cd34ef56",))
    d = r.decide(t, [cand(10, text="AB12CD34EF56")], claimed=frozenset({10}))
    assert d.auto is None and [c.event_id for c, _ in d.review] == [10]


def test_operation_ids_take_only_long_bank_identifiers():
    assert r.operation_ids({"id": "bybit-2026internal", "reference": "ABCDEFGH12", "receiptId": 123456789, "amount": 5, "invoiceId": "x"}) == (
        "abcdefgh12", "123456789")
    assert r.operation_ids(None) == ()


def test_weak_matches_are_dropped_and_review_is_capped():
    assert r.decide(tx(), [cand(10, origin="text", dt=3, text="x")]).review == []
    many = [cand(i, origin="text", text="Hetzner") for i in range(10)]
    assert len(r.decide(tx(), many).review) == r.REVIEW_PER_TX


def test_flag_off_by_default(monkeypatch):
    monkeypatch.delenv("D3_RECEIPTS", raising=False)
    assert not r.enabled()
    monkeypatch.setenv("D3_RECEIPTS", "on")
    assert r.enabled()


class _Res:
    def __init__(self, rows=(), rowcount=1):
        self._rows, self.rowcount = list(rows), rowcount

    def all(self):
        return self._rows

    def mappings(self):
        return self


class _Session:
    def __init__(self, txs, cands):
        self.txs, self.cands, self.writes, self.commits, self.sql = [txs, []], cands, [], 0, []

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.sql.append(sql)
        if "t.id > :after" in sql:
            return _Res(self.txs.pop(0))
        if "JOIN event_money" in sql and "ANY" in sql:
            return _Res(self.cands)
        if "SELECT DISTINCT event_id" in sql:
            return _Res([])
        self.writes.append((sql.split()[0], params))
        return _Res()

    async def commit(self):
        self.commits += 1


def _db_rows():
    txs = [(1, AT, "-25.00", "USD", "Hetzner Online", "self", {"reference": "BANKREF12345"}),
           (2, AT, "-9.00", "USD", "Cafe", "self", {})]
    cands = [(1, 10, AT, "attachment", "gmail", "Invoice Hetzner 25 USD ref BANKREF12345"),
             (2, 20, AT, "text", "telegram", "Cafe 9 USD")]
    return txs, cands


@pytest.mark.asyncio
async def test_run_dry_run_writes_nothing_and_apply_needs_flag(monkeypatch):
    monkeypatch.delenv("D3_RECEIPTS", raising=False)
    s = _Session(*_db_rows())
    rep = await r.run(s, apply=False)
    assert (rep.transactions, rep.auto, rep.review, rep.written) == (2, 1, 1, 0) and s.writes == []
    with pytest.raises(PermissionError):
        await r.run(_Session(*_db_rows()), apply=True)


@pytest.mark.asyncio
async def test_run_apply_links_strong_and_suggests_weak(monkeypatch):
    monkeypatch.setenv("D3_RECEIPTS", "on")
    s = _Session(*_db_rows())
    rep = await r.run(s, apply=True)
    puts = [p for k, p in s.writes if k == "INSERT"]
    assert {(p["tx"], p.get("kind", "receipt"), p["by"]) for p in puts} == {
        (1, "receipt", r.AUTO), (2, "receipt_candidate", r.REVIEW)}
    assert any("NOT EXISTS" in q for q in s.sql)   # автосвязь — одним оператором с защитой от повтора чека
    assert rep.written == 2 and s.commits == 1
    # перед автосвязью снимаются только собственные предложения (d3:review)
    assert any(k == "DELETE" and p["by"] == r.REVIEW for k, p in s.writes)


@pytest.mark.asyncio
async def test_review_decisions_and_rollback_touch_only_own_rows():
    s = _Session([], [])
    assert await r.decide_review(s, 2, 20, accept=True) is True
    upd = [p for k, p in s.writes if k == "UPDATE"][0]
    assert upd["kind"] == "receipt" and upd["by"] == "owner" and upd["review"] == r.REVIEW
    s = _Session([], [])
    await r.decide_review(s, 2, 20, accept=False)
    assert [p for k, p in s.writes if k == "UPDATE"][0]["kind"] == "receipt_rejected"
    s = _Session([], [])
    await r.rollback(s)
    assert s.writes[0][1] == {"a": r.AUTO, "r": r.REVIEW}
    assert "owner" not in str(s.sql[0])
    await r.review_list(s)
    await r.unmatched_receipts(s)


@pytest.mark.asyncio
async def test_auto_link_lost_to_concurrent_run_becomes_review_suggestion(monkeypatch):
    """Параллельный прогон успел раньше (0 строк на автосвязи) — пара остаётся предложением."""
    monkeypatch.setenv("D3_RECEIPTS", "on")

    class Racing(_Session):
        async def execute(self, stmt, params=None):
            if "NOT EXISTS" in str(stmt) and "INSERT" in str(stmt):
                self.sql.append(str(stmt))
                self.writes.append(("INSERT_AUTO", params))
                return _Res(rowcount=0)
            return await super().execute(stmt, params)

    s = Racing(*_db_rows())
    rep = await r.run(s, apply=True)
    assert rep.taken == 1
    kinds = {(p["tx"], p["kind"]) for k, p in s.writes if k == "INSERT"}
    assert (1, "receipt_candidate") in kinds and (1, "receipt") not in kinds


@pytest.mark.asyncio
async def test_owner_confirm_lost_race_returns_false_and_rolls_back():
    from sqlalchemy.exc import IntegrityError

    class Losing(_Session):
        rolled = 0

        async def execute(self, stmt, params=None):
            if str(stmt).startswith("UPDATE"):
                raise IntegrityError("x", {}, Exception("duplicate"))
            return await super().execute(stmt, params)

        async def rollback(self):
            self.rolled += 1

    s = Losing([], [])
    assert await r.decide_review(s, 2, 20, accept=True) is False and s.rolled == 1


def test_migration_110_adds_only_a_partial_unique_index():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2] / "infra/migrations"
    up = (root / "110_fin_tx_links_one_receipt.sql").read_text(encoding="utf-8")
    assert "CREATE UNIQUE INDEX IF NOT EXISTS ux_fin_tx_links_one_receipt" in up and "WHERE kind = 'receipt'" in up
    assert "DROP" not in up.replace("DROP INDEX", "")
    down = (root / "rollback/110_fin_tx_links_one_receipt.down.sql").read_text(encoding="utf-8")
    assert "DROP INDEX IF EXISTS ux_fin_tx_links_one_receipt" in down and "DROP TABLE" not in down
