"""Операцию из предложенной пары перевода второй раз не спрашивают. Данные выдуманы."""
import json
from datetime import timedelta

import pytest
from dashboard.console.financier import backlog, journal, suggestions
from financier_support import sql
from test_financier_own_transfer import (  # noqa: F401 — фикстуры
    CTX,
    DONE,
    _leg,
    _model,
    _open,
    clock,
    queue,
)

pytestmark = pytest.mark.asyncio
HOUR = timedelta(hours=1)
ASK = json.dumps({"tool": "owner.ask", "args": {"question": "Что за магазин?"}})


async def _pass(clock, ask):  # noqa: F811
    clock.now += HOUR
    return (await backlog.backlog_pass(CTX, ask))["result"]


async def _asked():
    return [(row["key"], (row["payload"].get("similar") or {}).get("tx_ids")) for row in await _open("question")]


async def _pair(key):
    return next(row["id"] for row in await _open("explanation") if row["key"] == key)


async def _stable(db, clock, ask):  # noqa: F811
    before = await sql(db, "SELECT * FROM financier_suggestions ORDER BY id")
    for _ in range(2):
        assert await _pass(clock, ask) == {}
    assert await sql(db, "SELECT * FROM financier_suggestions ORDER BY id") == before


async def test_a_pair_leaves_the_group_question_and_a_refused_one_returns(queue, clock):  # noqa: F811
    for ident in (1, 2, 3):
        await _leg(queue, ident, f"-{ident + 6}", at=f"2026-01-0{ident} 09:00:00")
    ask, _ = _model(ASK, DONE)
    await _pass(clock, ask)
    assert await _asked() == [("1", [1, 2, 3])]
    await _leg(queue, 11, "7", account=2, at="2026-01-01 09:00:01")
    await _leg(queue, 12, "8", account=2, at="2026-01-02 09:00:01")
    assert await _pass(clock, ask) == {"own_transfer": 4}
    assert await _asked() == [("3", [3])] and len(await _open("explanation")) == 2
    assert await journal.refused_in([1, 2, 3]) == set()  # прежний состав закрыл код, а не владелец
    await _stable(queue, clock, ask)
    await _leg(queue, 4, "-5", at="2026-01-04 09:00:00")
    assert await _pass(clock, ask) == {"known_group": 1}
    assert await _asked() == [("3", [3, 4])]  # новая операция группы не возвращает в вопрос половины пар

    await sql(queue, "UPDATE financier_suggestions SET status='accepted' WHERE key='transfer:1:11'")
    assert await _pass(clock, ask) == {} and await _asked() == [("3", [3, 4])]  # принятая пара в вопрос не возвращается
    await _stable(queue, clock, ask)
    clock.now += HOUR
    assert await suggestions.reject(await _pair("transfer:2:12"))
    assert await _pass(clock, ask) == {"known_group": 1, "reviewed": 1}
    assert await _asked() == [("3", [2, 3, 4])]
    await _stable(queue, clock, ask)
    assert await sql(queue, "SELECT count(*) FROM fin_transactions WHERE status IS NOT NULL") == [(0,)]


async def test_a_question_left_from_before_the_pairs_is_closed_by_the_next_pass(queue, clock):  # noqa: F811
    for ident in (1, 2):
        await _leg(queue, ident, f"-{ident + 6}", at=f"2026-01-0{ident} 09:00:00")
        await _leg(queue, ident + 10, f"{ident + 6}", account=2, at=f"2026-01-0{ident} 09:00:01")
    ask, _ = _model(DONE)
    assert await _pass(clock, ask) == {"own_transfer": 4}
    await suggestions.ask_owner(1, {"question": "Что это?", "similar": {"tx_ids": [1, 2]}})
    assert await _pass(clock, ask) == {} and await _asked() == []
    assert await journal.refused_in([1, 2]) == set() and len(await _open("explanation")) == 2
    await _stable(queue, clock, ask)

    await sql(queue, "UPDATE financier_suggestions SET status='accepted' WHERE key='transfer:1:11'")
    assert await _pass(clock, ask) == {} and await _asked() == []
    await _stable(queue, clock, ask)
    clock.now += HOUR
    assert await suggestions.reject(await _pair("transfer:2:12"))
    assert await _pass(clock, ask) == {"reviewed": 2}
    asked, = await _open("question")
    assert (asked["key"], asked["payload"]["question"], asked["payload"]["similar"]["tx_ids"]) == ("2", "Что это?", [2])
    await _stable(queue, clock, ask)
    assert await suggestions.reject(asked["id"])  # отказ владельца окончательный
    await _stable(queue, clock, ask)


@pytest.mark.parametrize("decision", ["accepted", "rejected"])
async def test_a_question_about_one_operation_follows_its_pair(queue, clock, decision):  # noqa: F811
    await _leg(queue, 1, "-7")
    ask, _ = _model(DONE)
    await _pass(clock, ask)
    await suggestions.ask_owner(1, {"question": "Что это?"})
    await _leg(queue, 2, "7", account=2, at="2026-01-05 09:00:01")
    assert await _pass(clock, ask) == {"own_transfer": 2} and await _asked() == []
    assert await journal.refused_in([1]) == set()
    await _stable(queue, clock, ask)
    clock.now += HOUR
    if decision == "accepted":
        await sql(queue, "UPDATE financier_suggestions SET status='accepted' WHERE key='transfer:1:2'")
        assert await _pass(clock, ask) == {} and await _asked() == []
    else:
        assert await suggestions.reject(await _pair("transfer:1:2"))
        await _pass(clock, ask)
        assert await _asked() == [("1", None)]
    await _stable(queue, clock, ask)
