"""FIN-10: проход читает журнал операций один раз, решения от этого не меняются. Данные выдуманные."""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from contextlib import contextmanager

import pytest
from financier_support import NOW, sql
from sqlalchemy import event
from test_financier_auto_rules import auto_db  # noqa: F401 — фикстура
from test_financier_backlog import (  # noqa: F401 — фикстура clock
    DONE,
    _add,
    _model,
    clock,
)
from test_financier_by_code import (  # noqa: F401 — фикстура code_db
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


async def _result(db):
    tables = {"financier_suggestions": "kind, key, tx_id, payload, status, decided_by",
              "financier_seen": "subject, fingerprint, attempts, outcome", "fin_auto_journal": "tx_id, rule, action, explanation",
              "fin_explanations": "tx_id, status, explanation, explained_by, rule, linked_tx_id"}
    return {name: sorted(map(repr, await sql(db, f"SELECT {columns} FROM {name}"))) for name, columns in tables.items()}


async def _run(db, clock, passes=3):  # noqa: F811
    ask, calls = _model(DONE)
    found = []
    with _counted() as seen:
        for _ in range(passes):
            body = await _pass(clock, ask)
            found.append([{k: v for k, v in body.items() if k != "at"}, await _result(db), len(calls), dict(seen)])
    return found


async def test_dump(code_db, clock):  # noqa: F811
    await _ledger(code_db)
    found = await _run(code_db, clock)
    with open(os.environ["DUMP"], "w", encoding="utf-8") as f:
        json.dump(found, f, ensure_ascii=False, indent=1, default=str)
