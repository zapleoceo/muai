"""Предел прогонов на модель: счёт по базе, проверка до взятия карточки, гонка и перезапуск."""
from __future__ import annotations

from dataclasses import replace

import pytest
from office_broker_fake import FakeBroker
from office_e4_synthetic import SyntheticAccess, open_task, router, set_policy
from sqlalchemy import select
from test_office_broker_admission import _claims, pickup  # noqa: F401
from test_office_broker_executor import MODEL, PRINCIPAL, env  # noqa: F401
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.dispatch import live
from vera_shared.office.executors import broker_model, broker_pickup
from vera_shared.office.executors.broker_adapter import BrokerExecutor
from vera_shared.office.executors.broker_config import parse_workers
from vera_shared.office.executors.broker_marks import CLAIMED_MODEL
from vera_shared.office.executors.broker_model import (
    AstraUnavailable,
    ModelsBusy,
    choose,
)
from vera_shared.office.executors.broker_model_gate import ReadCatalog, model_gate
from vera_shared.office.executors.broker_model_limits import running_in

pytestmark = pytest.mark.asyncio
OPUS = "claude-opus-5-6"
CATALOG = (f"claude-sub/{OPUS}", f"claude-sub/{MODEL}", "codex-sub/gpt-6.2-astra", "codex-sub/gpt-6-astra",
           "codex-sub/gpt-6.1-sol")


def _worker(limits, models=None, parallel=4):
    (w,) = parse_workers(f"{PRINCIPAL}=claude:{MODEL}@acc-main/{parallel}")
    return replace(w, model_limits=limits, models=models)


async def _executor(db, broker, worker):
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess())
    await ex.register()
    await ex.tick()
    await set_policy(db, [PRINCIPAL])
    return ex


def _broker():
    broker = FakeBroker()
    broker.catalog = CATALOG
    return broker


async def _running() -> dict[str, int]:
    async with get_session() as s:
        return dict(await running_in(s, PRINCIPAL))


async def test_a_card_without_a_free_model_stays_in_the_queue(sqlite_db, pickup):  # noqa: F811
    broker = _broker()
    ex = await _executor(sqlite_db, broker, _worker({MODEL: 1}, (MODEL,)))
    for card in ("t1", "t2"):
        await open_task(sqlite_db, card)
    assert await ex._pick() == "accepted"
    assert [await ex._pick() for _ in range(3)] == [None] * 3
    assert sum((await _claims(sqlite_db)).values()) == 1 and len(broker.submitted) == 1
    assert await _running() == {MODEL: 1}


async def test_a_busy_model_gives_way_to_another_ticked_one(sqlite_db, pickup):  # noqa: F811
    broker = _broker()
    ex = await _executor(sqlite_db, broker, _worker({MODEL: 1, OPUS: 1}))
    for card in ("t1", "t2", "t3"):
        await open_task(sqlite_db, card)
    assert [await ex._pick() for _ in range(3)] == ["accepted", "accepted", None]
    assert [req.model for req in broker.submitted] == [MODEL, OPUS]


async def test_the_count_survives_a_restart(sqlite_db, pickup):  # noqa: F811
    """Новый процесс ничего не помнит о прогонах, но место модели уже занято в базе."""
    broker, worker = _broker(), _worker({MODEL: 1}, (MODEL,))
    ex = await _executor(sqlite_db, broker, worker)
    for card in ("t1", "t2"):
        await open_task(sqlite_db, card)
    assert await ex._pick() == "accepted"
    fresh = BrokerExecutor(worker, broker, access=SyntheticAccess())
    await fresh.register()
    assert await fresh._pick() is None and len(broker.submitted) == 1


async def test_a_taken_card_holds_the_place_before_its_run(sqlite_db, pickup):  # noqa: F811
    """Процесс взял карточку и упал до постановки: второй процесс её модель уже не получит."""
    broker, worker = _broker(), _worker({MODEL: 1}, (MODEL,))
    ex = await _executor(sqlite_db, broker, worker)
    for card in ("t1", "t2"):
        await open_task(sqlite_db, card)
    gate = await model_gate(worker, broker)
    free = (await broker.capacity(worker.capability)).projects
    both = [await broker_pickup.pick_task(ex._held(), free, SyntheticAccess(), gate=gate) for _ in range(2)]
    assert [one is not None for one in both] == [True, False] and await _running() == {MODEL: 1}
    async with sqlite_db() as s:
        data = list(await s.scalars(select(RoomTaskEventRow.data).where(RoomTaskEventRow.kind == "claimed")))
    assert [one[CLAIMED_MODEL] for one in data] == [MODEL]


async def test_an_offer_without_a_free_model_is_declined_before_the_lease(sqlite_db, env):  # noqa: F811
    broker = _broker()
    ex = await _executor(sqlite_db, broker, _worker({MODEL: 1}, (MODEL,)))
    for card in ("t1", "t2"):
        await open_task(sqlite_db, card)
        assert await live.offer_due(router(), "main", card) == 1
        await ex.tick()
    async with sqlite_db() as s:
        holders = {row.task_id: row.lease_holder for row in await s.scalars(select(RoomTaskRow))}
    assert holders == {"t1": PRINCIPAL, "t2": None}
    assert sum((await _claims(sqlite_db)).values()) == 1


async def test_limits_equal_to_the_shared_one_change_nothing():
    worker = _worker({MODEL: 4, OPUS: 9})
    assert worker.tight_limits == {} and await model_gate(worker, FakeBroker()) is None


@pytest.mark.parametrize(("models", "busy", "launched"), [
    (("sonnet", "opus"), {MODEL}, OPUS), (("sonnet",), {MODEL}, None), ((), {MODEL, OPUS}, None),
    (("opus", "sonnet"), {OPUS}, MODEL), (("haiku",), {MODEL}, OPUS)])
async def test_only_suitable_models_replace_a_busy_one(models, busy, launched):
    pick = choose(_worker({}), ReadCatalog(CATALOG), models, False, frozenset(busy))
    if launched is None:
        with pytest.raises(ModelsBusy):
            await pick
    else:
        assert (await pick)[0].launched == launched


async def test_a_complex_codex_card_waits_for_a_free_astra():
    (w,) = parse_workers("broker-codex=codex:gpt-6.1-sol@acc-2/4")
    both = frozenset({"gpt-6.2-astra", "gpt-6-astra"})
    pick, strict = await choose(w, ReadCatalog(CATALOG), ("astra",), False, frozenset({"gpt-6.2-astra"}))
    assert (pick.launched, strict) == ("gpt-6-astra", True)
    with pytest.raises(ModelsBusy):
        await choose(w, ReadCatalog(CATALOG), ("astra",), False, both)
    with pytest.raises(AstraUnavailable):
        await choose(replace(w, models=("gpt-6.1-sol",)), ReadCatalog(CATALOG), ("astra",), False, frozenset())


async def test_the_place_is_checked_again_at_the_submission(sqlite_db, pickup, monkeypatch):  # noqa: F811
    broker = _broker()
    ex = await _executor(sqlite_db, broker, _worker({MODEL: 1}, (MODEL,)))
    await open_task(sqlite_db, "t1")

    async def full(*_a, **_k):
        return frozenset({MODEL})

    monkeypatch.setattr(broker_model, "busy_models", full)
    assert await ex._pick() == "no_room" and not broker.submitted
    async with sqlite_db() as s:
        task = await s.get(RoomTaskRow, ("main", "t1"))
    assert (task.status, task.lease_holder) == ("open", None)
