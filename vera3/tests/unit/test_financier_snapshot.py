"""FIN-10: проход читает журнал операций один раз, решения от этого не меняются. Данные выдуманные."""
from __future__ import annotations

import re
from collections import Counter
from contextlib import contextmanager
from datetime import timedelta

import pytest
from dashboard.console.financier import backlog, backlog_groups, suggestions
from financier_support import NOW
from sqlalchemy import event
from test_financier_auto_rules import auto_db  # noqa: F401 — фикстура
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    DONE,
    _add,
    _model,
    clock,
)
from test_financier_by_code import (  # noqa: F401 — фикстура code_db
    CTX,
    FEE,
    _half,
    _op,
    _pass,
    code_db,
)
from test_financier_owner_rules import _answer, rules_db  # noqa: F401 — фикстура
from vera_shared.db.engine import get_engine

pytestmark = pytest.mark.asyncio


async def _ledger(db):
    """Правило владельца, его ответ о группе, перевод себе, плата банку, магазин, люди и операции без получателя."""
    await _add(db, 1, name="Shop One", at="2026-01-05 09:00:00")
    await _answer(db, 1, "Продукты", NOW)
    await _add(db, 50, name="Corner Cafe", at="2026-01-06 09:00:00")
    await _answer(db, 50, "Обеды", NOW, future=False)
    for ident in (2, 3):
        await _add(db, ident, name="Shop One", amount=f"-{ident}", at="2026-12-19 10:30:00")
    for ident in range(51, 55):
        await _add(db, ident, name="Corner Cafe", amount=f"-{ident}", at="2026-02-06 09:00:00")
    for ident in range(10, 20):
        await _add(db, ident, name="Lone Store", amount=f"-{ident}", at="2026-03-06 09:00:00")
    for ident in range(20, 26):
        await _add(db, ident, name="Ivan P", amount=f"-{ident}", at="2026-04-06 09:00:00", kind="statement")
    await _half(db, 30, "-900")
    await _half(db, 31, "900", 2, "09:01:00")
    for ident in (40, 41, 42):
        await _add(db, ident, name=None, amount=f"-{ident}", at="2026-05-06 09:00:00")
    for ident in (60, 61):
        await _op(db, ident, f"-{ident}", name=FEE, day="2026-12-20")


@contextmanager
def _counted():
    """Сколько запросов ушло в базу: всего, к каталогу и за всем журналом операций."""
    seen = Counter()

    def on(_conn, _cursor, statement, *_):
        seen["all"] += 1
        seen["catalogue"] += bool(re.search(r"PRAGMA|sqlite_master", statement))
        seen["journal"] += "s.subject = 'tx:' || CAST(t.id AS TEXT)" in statement and "t.id IN (" not in statement
    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", on)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", on)


async def test_each_decision_sees_the_ledger_as_it_is(code_db, clock, monkeypatch):  # noqa: F811
    """Запомненные группы дают то же, что новое чтение журнала, и после решений самого прохода: второго решения нет."""
    await _ledger(code_db)
    remembered, checked = backlog_groups.group_rows, []

    async def both(refs, tx):
        found = await remembered(refs, tx)
        token = backlog_groups._members.set(None)
        try:
            assert found == await remembered(refs, tx)
        finally:
            backlog_groups._members.reset(token)
        checked.append(tx["id"])
        return found
    monkeypatch.setattr(backlog_groups, "group_rows", both)
    ask, calls = _model(DONE)
    body = await _pass(clock, ask)
    assert len(checked) > 15 and "failed" not in body["result"] and len(calls) == 2
    asked = [i for r in await suggestions.open_list() if r["kind"] == "question"
             for i in (r["payload"].get("similar") or {"tx_ids": [r["tx_id"]]})["tx_ids"]]
    assert asked and len(asked) == len(set(asked))


async def test_a_pass_reads_the_ledger_a_fixed_number_of_times(code_db, clock):  # noqa: F811
    """До FIN-10 журнал целиком читался 22 раза, до FIN-09 на проход уходило 2752 запроса."""
    await _ledger(code_db)
    clock.now += timedelta(hours=1)
    with _counted() as seen:  # один проход: что код не решил, он отдаёт роли движка и модели не ждёт
        body = await backlog.backlog_pass(CTX, model=True)
    assert body["result"]["pending"] == 2 and "failed" not in body["result"]
    assert seen["journal"] <= 6 and seen["all"] <= 1700
