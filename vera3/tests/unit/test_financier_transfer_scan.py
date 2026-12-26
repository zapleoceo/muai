"""Поиск переводов частями: ограниченное чтение за проход, полный круг, продолжение с места. Данные выдуманы."""
import random
from datetime import timedelta

import pytest
from dashboard.console.financier import (
    backlog,
    backlog_state,
    deps_ledger,
    own_transfer,
    review_memory,
    suggestions,
    transfer_scan,
)
from dashboard.console.financier.deps_plan import as_tx
from financier_support import NOW, sql
from test_financier_backlog import (  # noqa: F401 — фикстуры
    DONE,
    _model,
    clock,
    queue,
)
from test_financier_own_transfer import CTX, _leg
from vera_shared.finance import explain_rules

pytestmark = pytest.mark.asyncio
START = NOW - timedelta(days=300)
SIZE = 1000


async def _journal(db, rows):
    """Операции (номер, счёт, время, сумма, валюта), уже разобранные кодом."""
    await sql(db, "INSERT INTO fin_transactions (id, account_id, op_type, at, day, amount, currency, counterparty_raw)"
                  " VALUES (:i, :a, 'statement', :at, '2026-02-01', :m, :c, 'Shop')",
              [{"i": i, "a": a, "at": f"{at:%Y-%m-%d %H:%M:%S}", "m": m, "c": c} for i, a, at, m, c in rows])
    await sql(db, "INSERT INTO financier_seen (subject, fingerprint, attempts, outcome, updated_at)"
                  " VALUES (:s, 'd:old', 0, 'done', :at)", [{"s": f"tx:{row[0]}", "at": NOW} for row in rows])


async def _long(db, pairs):
    """Длинный журнал без совпадений, в котором половины пар стоят далеко друг от друга по номерам."""
    rows = {i: (i, 1, START + timedelta(hours=i), f"-{1000 + i}", "USD") for i in range(1, SIZE + 1)}
    for n, (one, other) in enumerate(pairs, start=1):
        at = START + timedelta(days=n)
        rows[one], rows[other] = (one, 1, at, f"-{n}", "USD"), (other, 2, at + timedelta(seconds=n), str(n), "USD")
    await _journal(db, rows.values())


def _count(monkeypatch):
    read = []

    def counted(real):
        async def call(*args, **kwargs):
            found = await real(*args, **kwargs)
            read.append(len(found))
            return found
        return call
    for name in ("transactions", "opposite"):
        monkeypatch.setattr(deps_ledger, name, counted(getattr(deps_ledger, name)))
    return read


async def _transfers():
    return {row["key"] for row in await suggestions.open_list(1000) if row["key"].startswith("transfer:")}


async def test_the_scan_gives_the_same_pairs_as_the_whole_journal(queue, monkeypatch):  # noqa: F811
    dice = random.Random(7)
    await sql(queue, "INSERT INTO fin_accounts VALUES (3, 'Третий', 'USD', 'mono:k2'), (4, 'Чужой', 'USD', 'mono:foreign')")
    await _journal(queue, [
        (i, dice.randint(1, 4), START + timedelta(minutes=150 * dice.randint(0, 60) + dice.choice((0, 0, 0, 3, 60))),
         str(dice.choice((-1, 1)) * dice.randint(1, 9)), dice.choice(("USD", "UAH"))) for i in range(1, 401)])
    everything = {}
    while page := await deps_ledger.transactions(CTX.refs, after_id=max(everything, default=0), limit=200):
        everything |= {tx["id"]: as_tx(tx) for tx in page}
    mutual = explain_rules.transfer_pairs(everything.values())
    whole = {one: other for one, other in mutual.items()
             if abs(everything[one].at - everything[other].at) <= explain_rules.CLOSE}
    assert whole and len(mutual) > len(whole)  # есть и далёкие пары
    monkeypatch.setattr(transfer_scan, "PAGE", 37)
    found, scan = set(), await transfer_scan.advance(CTX.refs, {})
    while scan.cursor:
        found |= {*scan.waiting}
        scan = await transfer_scan.advance(CTX.refs, {"cursor": scan.cursor})
    assert found | {*scan.waiting} == set(whole) == {*await own_transfer.unreviewed(CTX.refs)}
    for one in everything:
        pair = await own_transfer.pair_of({"id": one, "currency": "USD"}, CTX.refs)
        assert (pair and pair.other(one)) == whole.get(one)


async def test_a_long_journal_is_read_in_bounded_parts(queue, monkeypatch):  # noqa: F811
    monkeypatch.setattr(transfer_scan, "PAGE", 100)
    pairs = [(1, SIZE), (99, 101), (230, 830), (460, 461)]
    await _long(queue, pairs)
    read, passes = _count(monkeypatch), 0
    ask, calls = _model(DONE)
    while True:
        read.clear()
        state = await backlog.backlog_pass(CTX, ask)
        passes += 1
        assert sum(read) <= 5 * transfer_scan.PAGE
        if not state["transfers"]["cursor"]:
            break
    assert passes <= SIZE // transfer_scan.PAGE + 2 and not calls
    assert await _transfers() == {f"transfer:{one}:{other}" for one, other in pairs}
    before = await sql(queue, "SELECT id, key FROM financier_suggestions ORDER BY id")
    for _ in range(3):
        assert (await backlog.backlog_pass(CTX, ask))["result"] == {}
    assert await sql(queue, "SELECT id, key FROM financier_suggestions ORDER BY id") == before


async def test_a_crowd_of_equal_operations_stays_bounded(queue, monkeypatch):  # noqa: F811
    await _journal(queue, [(i, 1 + i % 2, START, "5" if i % 2 else "-5", "USD") for i in range(1, 1001)])
    read = _count(monkeypatch)
    scan = await transfer_scan.advance(CTX.refs, {})
    assert scan.waiting == [] and scan.cursor == transfer_scan.PAGE and sum(read) <= 5 * transfer_scan.PAGE


async def test_the_scan_goes_on_after_a_failed_pass_and_a_restart(queue, monkeypatch):  # noqa: F811
    await _long(queue, [(250, 350)])
    ask, _ = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    saved = (await backlog_state.state())["transfers"]
    assert saved["cursor"] == transfer_scan.PAGE and not await _transfers()

    async def broken(*_):
        raise RuntimeError("down")
    with monkeypatch.context() as down:
        down.setattr(backlog.bank_offers, "refresh", broken)
        await backlog.guarded(CTX, ask)
    state = await backlog_state.state()
    assert state["error_kind"] == "RuntimeError" and state["transfers"] == saved  # часть будет прочитана снова
    await backlog.backlog_pass(CTX, ask)
    assert await _transfers() == {"transfer:250:350"}
    assert (await backlog_state.state())["transfers"]["cursor"] == 2 * transfer_scan.PAGE


async def test_found_operations_wait_for_their_turn(queue, monkeypatch):  # noqa: F811
    monkeypatch.setattr(backlog, "BATCH", 2)
    monkeypatch.setattr(transfer_scan, "PAGE", 6)
    for n in range(1, 6):
        await _leg(queue, 2 * n - 1, f"-{n}")
        await _leg(queue, 2 * n, str(n), account=2)
    for ident in range(1, 11):
        await review_memory.remember(f"tx:{ident}", "d:old", "done")
    ask, _ = _model(DONE)
    first = await backlog.backlog_pass(CTX, ask)
    assert first["transfers"]["waiting"] == [3, 4, 5, 6] and first["reasons"] == {"transfer": 4}
    for _ in range(6):
        state = await backlog.backlog_pass(CTX, ask)
    assert state["transfers"]["waiting"] == [] and state["left"] == 0 and len(await _transfers()) == 5


async def test_an_unavailable_ledger_keeps_the_place(queue, monkeypatch):  # noqa: F811
    async def away(*_, **__):
        raise ConnectionError
    place = {"transfers": {"cursor": 7, "waiting": [3]}}
    await backlog_state.save_state(place)
    monkeypatch.setattr(deps_ledger, "transactions", away)
    await backlog.guarded(CTX, None)
    state = await backlog_state.state()
    assert state["error_kind"] == "ConnectionError" and state["transfers"] == place["transfers"]


async def test_open_proposals_are_rechecked_in_turn(queue, monkeypatch):  # noqa: F811
    monkeypatch.setattr(backlog, "RECHECK", 2)
    for n in range(1, 6):
        await _leg(queue, 2 * n - 1, f"-{n}")
        await _leg(queue, 2 * n, str(n), account=2)
    ask, _ = _model(DONE)
    await backlog.backlog_pass(CTX, ask)
    assert len(await _transfers()) == 5
    checked, real = [], backlog._still_pair

    async def spy(ctx, key, tx_id):
        checked.append(key)
        return await real(ctx, key, tx_id)
    monkeypatch.setattr(backlog, "_still_pair", spy)
    await sql(queue, "UPDATE fin_transactions SET amount = 99 WHERE id = 10")
    for part in (2, 4, 5):
        await backlog.backlog_pass(CTX, ask)
        assert len(checked) == part
    assert len(set(checked)) == 5 and len(await _transfers()) == 4  # устаревшая пара снята за один круг
