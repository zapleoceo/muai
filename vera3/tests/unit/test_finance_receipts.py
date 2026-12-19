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


def test_unique_strong_receipt_is_linked_automatically():
    d = r.decide(tx(), [cand(10), cand(11, origin="text", dt=3, text="other")])
    assert d.auto and d.auto[0].event_id == 10 and d.review == []


def test_text_mention_alone_never_auto_links():
    d = r.decide(tx(), [cand(10, origin="text", text="Hetzner 25 USD today")])
    assert d.auto is None and [c.event_id for c, _ in d.review] == [10]


def test_two_close_strong_candidates_go_to_review_not_auto():
    d = r.decide(tx(), [cand(10), cand(11, dt=0.1)])
    assert d.auto is None and {c.event_id for c, _ in d.review} == {10, 11}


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
        if "FROM fin_postings t WHERE t.id >" in sql:
            return _Res(self.txs.pop(0))
        if "JOIN event_money" in sql and "ANY" in sql:
            return _Res(self.cands)
        self.writes.append((sql.split()[0], params))
        return _Res()

    async def commit(self):
        self.commits += 1


def _db_rows():
    txs = [(1, AT, "-25.00", "USD", "Hetzner Online"), (2, AT, "-9.00", "USD", "Cafe")]
    cands = [(1, 10, AT, "attachment", "gmail", "Invoice Hetzner 25 USD"),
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
    assert {(p["tx"], p["kind"], p["by"]) for p in puts} == {
        (1, "receipt", r.AUTO), (2, "receipt_candidate", r.REVIEW)}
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
