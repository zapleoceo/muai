"""Receipt of a Broker run: how the cache was counted, who answered and on which account."""
from __future__ import annotations

from datetime import datetime

import pytest
from dashboard.console.card_tokens import Receipt, token_rows
from sqlalchemy import select
from test_office_broker_executor import (  # noqa: F401
    FakeBroker,
    _offered,
    _ready,
    env,
)
from vera_shared.db.models import UsageLogRow
from vera_shared.office.executors.broker_usage import add_usage

CLAUDE = {"input_tokens": 32, "output_tokens": 10, "cache_read_tokens": 700}
NEW = {**CLAUDE, "cache_write_tokens": 50, "cache_in_input": False, "model": "model-a", "account_id": "owner"}
CODEX = {"input_tokens": 100, "output_tokens": 5, "cache_read_tokens": 80}


def total(*events: dict, provider: str | None = None) -> dict:
    spent: dict = {}
    for event in events:
        add_usage(spent, event, provider)
    return spent


def test_the_mark_of_the_broker_decides_what_the_input_holds():
    assert total(NEW) == {"tokens_in": 782, "tokens_out": 10, "cache_read_tokens": 700, "cache_write_tokens": 50,
                          "model_served": "model-a", "key_label": "owner"}
    # A long fresh input with a short cache: the numbers alone would hide the cache.
    assert total({**NEW, "input_tokens": 900})["tokens_in"] == 1650
    inside = total({**CODEX, "cache_in_input": True, "cache_write_tokens": None, "model": None, "account_id": "owner"})
    assert inside["tokens_in"] == 100 and "input_min" not in inside and inside["model_served"] is None


def test_an_older_broker_is_read_by_the_numbers():
    assert total(CODEX) == {"tokens_in": 100, "tokens_out": 5, "cache_read_tokens": 80}
    assert total(CLAUDE) == {"tokens_in": 732, "tokens_out": 10, "cache_read_tokens": 700, "input_min": 1}
    # The executor is known, so a short cache of Claude is not hidden by a long input.
    assert total({**CLAUDE, "input_tokens": 5000}, provider="claude-sub")["tokens_in"] == 5700
    assert total({**CLAUDE, "cache_read_tokens": 0}, provider="claude-sub")["input_min"] == 1
    assert "input_min" not in total(CODEX, provider="codex-sub")
    # The Broker was updated in the middle of a run: each event is read by its own rule.
    mixed = total(CLAUDE, NEW)
    assert mixed["tokens_in"] == 732 + 782 and mixed["input_min"] == 1
    assert mixed["model_served"] is None and mixed["key_label"] is None


def test_a_name_is_kept_only_if_every_event_agrees():
    assert total(NEW, NEW)["model_served"] == "model-a"
    assert total(NEW, {**NEW, "model": "model-b"}, NEW)["model_served"] is None
    assert total({**NEW, "account_id": "person@example.com"})["key_label"] is None


def test_an_unreported_counter_leaves_a_lower_bound():
    assert total({**NEW, "cache_write_tokens": None})["input_min"] == 1
    assert "tokens_in" not in total({**NEW, "input_tokens": None})
    # A turn without its input or output next to a full one: the sum is known, but not whole.
    for lost in ("input_tokens", "output_tokens"):
        for turns in ((NEW, {**NEW, lost: None}), ({**NEW, lost: None}, NEW)):
            assert total(*turns)["input_min"] == 1
    assert "input_min" not in total(NEW, NEW)


@pytest.mark.asyncio
@pytest.mark.parametrize(("event", "spent", "names", "short"), [
    (NEW, (782, 700, 10), ("model-a", "owner"), False), (CLAUDE, (732, 700, 10), (None, None), True)])
async def test_the_receipt_reaches_the_card(sqlite_db, env, event, spent, names, short):  # noqa: F811
    broker = FakeBroker()
    ex = await _ready(sqlite_db, broker)
    await _offered(sqlite_db, ex, "t-usage")
    [run_id] = broker.queued
    broker.emit(run_id, "usage", **event)
    broker.emit(run_id, "run.completed", final_text="готово")
    await ex.pump()
    async with sqlite_db() as s:
        [row] = (await s.scalars(select(UsageLogRow).where(UsageLogRow.workflow == "office-run"))).all()
    assert row.meter.get("cache_write") == event.get("cache_write_tokens")
    receipt = Receipt(row.receipt_key, datetime(2026, 12, 24), row.workflow, row.provider, row.key_label,
                      row.tokens_in, row.tokens_out, None, True, row.meter)
    [shown] = token_rows([receipt])
    assert (shown["input"], shown["cache"], shown["output"]) == spent
    assert (shown["model"], shown["account"]) == names and receipt.input_min is short
    assert row.provider == "claude-sub" and shown["billing"] == "subscription"
