"""Незакрытую постановку первым получает тот, кто её ставил: другому брокер на тот же ключ ответит
409. Прежнего нет — карточку берёт другой, второго прогона не ставит и называет прежнего."""
from __future__ import annotations

import pytest
from sqlalchemy import select
from test_office_broker_publication import PRINCIPAL, _grant, _task, env  # noqa: F401
from test_office_broker_recovery import _crash, _reopen
from vera_shared.db.models_office_offers import OfficeOfferRow
from vera_shared.db.models_office_registry import OfficeExecutorRow
from vera_shared.office.dispatch import live, offers_repo

pytestmark = pytest.mark.asyncio
OTHER = "broker-codex"


async def _unclear(db, monkeypatch) -> tuple:
    """Ответ брокера потерян: прогон 101 есть, но Офис знает только ключ."""
    from test_office_broker_executor import FakeBroker, _offered, _ready

    monkeypatch.setenv("OFFICE_EXECUTOR_TIERS", f"{PRINCIPAL}:primary,{OTHER}:primary")
    broker = FakeBroker()
    broker.lose_answer = True
    ex = await _ready(db, broker)
    await _grant(PRINCIPAL, OTHER)
    await _offered(db, ex)
    assert (await _task(db)).status == "blocked"
    broker.lose_answer = False
    return ex, broker


async def _other(broker):
    from office_e4_synthetic import SyntheticAccess
    from vera_shared.office.executors.broker_adapter import BrokerExecutor
    from vera_shared.office.executors.broker_config import parse_workers

    (worker,) = parse_workers(f"{OTHER}=codex:gpt-6.1-sol@acc-2")
    ex = BrokerExecutor(worker, broker, access=SyntheticAccess())
    await ex.register()
    await ex.tick()
    return ex


async def test_the_submitter_gets_the_card_first(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import router

    ex, broker = await _unclear(sqlite_db, monkeypatch)
    other = await _other(broker)
    first, second = ex.holder.instance_id, other.holder.instance_id
    async with sqlite_db() as s:  # прежний на связи, но занят: карточка ждёт его
        for ranked, expected in (((second, first), (first,)), ((second,), ())):
            assert await offers_repo.submitter_first(s, "main", "t1", ranked) == expected
    await _reopen(sqlite_db)
    assert await live.offer_due(router(), "main", "t1") == 1
    async with sqlite_db() as s:
        assert await s.scalar(select(OfficeOfferRow.executor_id).where(
            OfficeOfferRow.state == "sent")) == first
    await ex.tick()
    assert len(broker.submitted) == 1 and ex.runs[("main", "t1")].run_id == 101


async def test_paused_submitter_keeps_the_card_until_it_falls_silent(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import router

    ex, broker = await _unclear(sqlite_db, monkeypatch)
    other = await _other(broker)
    await _reopen(sqlite_db)
    await ex._hello(frozenset())  # пауза: заявка пуста, исполнитель на связи
    assert await live.offer_due(router(), "main", "t1") == 0
    assert len(broker.submitted) == 1
    async with sqlite_db() as s:  # процесс умер, статус остался прежним
        row = await s.get(OfficeExecutorRow, ex.holder.instance_id)
        row.last_seen_at -= offers_repo.SUBMITTER_SILENT
        await s.commit()
        second = (other.holder.instance_id,)
        assert await offers_repo.submitter_first(s, "main", "t1", second) == second


async def test_the_other_executor_names_the_missing_submitter(
        sqlite_db, env, monkeypatch) -> None:  # noqa: F811
    from office_e4_synthetic import router
    from vera_shared.office.executors.broker_marks import open_mark, submitter_of

    _, broker = await _unclear(sqlite_db, monkeypatch)
    await _crash(sqlite_db)
    await _reopen(sqlite_db)
    other = await _other(broker)
    assert await live.offer_due(router(), "main", "t1") == 1
    await other.tick()
    task = await _task(sqlite_db)
    assert (task.status, other.runs, len(broker.submitted)) == ("blocked", {}, 1)
    assert "verify key office:main:t1:1" in task.note
    assert f"submitted by {PRINCIPAL}, which was not available" in task.note
    async with sqlite_db() as s:  # след другого исполнителя прежнего не забывает
        mark = await open_mark(s, "main", "t1")
        assert (mark.agent, submitter_of(mark)) == (OTHER, PRINCIPAL)
