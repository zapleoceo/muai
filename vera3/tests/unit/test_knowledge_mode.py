"""KNOWLEDGE_QUEUE: выключено по умолчанию и при незнакомом значении, выключенный цикл не трогает базу."""
from __future__ import annotations

import logging
from datetime import datetime

import pytest
from brain_triage import facts_loop
from brain_triage import knowledge_loop as loop
from vera_shared.knowledge import facts_worker
from vera_shared.knowledge.intake import PassReport
from vera_shared.knowledge.mode import (
    FactsMode,
    QueueMode,
    facts_mode,
    facts_since,
    queue_mode,
)


@pytest.mark.parametrize(("value", "mode"), [
    (None, QueueMode.OFF), ("", QueueMode.OFF), ("off", QueueMode.OFF), ("on", QueueMode.OFF),
    ("1", QueueMode.OFF), ("shadow", QueueMode.SHADOW), (" Shadow ", QueueMode.SHADOW)])
def test_only_shadow_turns_it_on(monkeypatch, value, mode):
    monkeypatch.delenv("KNOWLEDGE_QUEUE", raising=False)
    if value is not None:
        monkeypatch.setenv("KNOWLEDGE_QUEUE", value)
    assert queue_mode() is mode


@pytest.mark.asyncio
async def test_off_ends_without_a_pass(monkeypatch):
    async def forbidden(*_):
        raise AssertionError("pass started")

    monkeypatch.setenv("KNOWLEDGE_QUEUE", "off")
    monkeypatch.setattr(loop, "run_pass", forbidden)
    await loop.knowledge_loop()


class _Stop(BaseException):
    pass


@pytest.mark.asyncio
async def test_a_failed_pass_is_logged_without_its_text(monkeypatch, caplog):
    pauses = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 3:
            raise _Stop

    async def run_pass(batch: int, pause: float) -> PassReport:
        if len(pauses) == 1:
            raise ValueError("somebody@example.org")
        return PassReport(changes=1, lost=2, journal_ok=False)

    async def drop_expired(limit: int) -> int:
        raise KeyError("other@example.org")

    monkeypatch.setenv("KNOWLEDGE_QUEUE", "shadow")
    monkeypatch.setattr(loop, "run_pass", run_pass)
    monkeypatch.setattr(loop, "drop_expired", drop_expired)
    monkeypatch.setattr(loop.asyncio, "sleep", sleep)
    with caplog.at_level(logging.INFO), pytest.raises(_Stop):
        await loop.knowledge_loop()
    assert "ValueError" in caplog.text and "изменений 1" in caplog.text and "журнала 2" in caplog.text
    assert "журнал изменений неисправен" in caplog.text
    assert "уборка не удалась, KeyError" in caplog.text
    assert "somebody" not in caplog.text and "other@" not in caplog.text


@pytest.mark.parametrize(("facts", "since", "queue", "mode"), [
    (None, "2027-01-10", "shadow", FactsMode.OFF), ("on", "2027-01-10", "shadow", FactsMode.OFF),
    ("rules", None, "shadow", FactsMode.OFF), ("rules", "вчера", "shadow", FactsMode.OFF),
    ("model", "2027-01-10", "off", FactsMode.OFF), ("rules", "2027-01-10", "shadow", FactsMode.RULES),
    (" Model ", "2027-01-10T12:00+02:00", "shadow", FactsMode.MODEL)])
def test_facts_need_a_mode_a_start_date_and_the_queue(monkeypatch, facts, since, queue, mode):
    for name, value in (("KNOWLEDGE_FACTS", facts), ("KNOWLEDGE_FACTS_SINCE", since), ("KNOWLEDGE_QUEUE", queue)):
        monkeypatch.delenv(name, raising=False)
        if value is not None:
            monkeypatch.setenv(name, value)
    assert facts_mode() is mode


def test_the_start_date_is_utc_without_a_zone(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_FACTS_SINCE", "2027-01-10T12:00+02:00")
    assert facts_since() == datetime(2027, 1, 10, 10)


@pytest.mark.asyncio
async def test_facts_off_never_touch_the_base(monkeypatch):
    async def forbidden(*_):
        raise AssertionError("pass started")

    monkeypatch.delenv("KNOWLEDGE_FACTS", raising=False)
    monkeypatch.setattr(facts_loop, "run_facts", forbidden)
    monkeypatch.setattr(facts_worker, "claim_items", forbidden)
    await facts_loop.facts_loop()
    assert not await facts_worker.run_facts(10)
