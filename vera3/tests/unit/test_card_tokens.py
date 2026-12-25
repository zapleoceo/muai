"""Tokens of a card: cache stays inside the input, a repeat adds nothing, unknown is not zero."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from dashboard.console.card_tokens import Receipt, token_rows, token_total

NOW = datetime(2026, 12, 20, 9)


def receipt(key: str, tokens_in: int = 0, tokens_out: int = 0, *, operation: str = "office-run", minutes: int = 0,
            success: bool = True, account: str | None = None, provider: str = "example", **meter) -> Receipt:
    return Receipt(key, NOW + timedelta(minutes=minutes), operation, provider, account, tokens_in, tokens_out,
                   1500, success, {"agent": "broker-claude", "counted": True, **meter})


def test_cache_is_a_part_of_the_input_and_a_repeat_adds_nothing():
    first = receipt("run:1", 100, 10, cache=40)
    [row] = token_rows([first, first])
    assert (row["calls"], row["input"], row["cache"], row["output"]) == (1, 100, 40, 10)
    assert token_total([row])["total"] == 110


def test_cache_reported_apart_from_the_input_is_added_to_it_once():
    """A Claude run of the Broker: 32 fresh tokens and 732501 read from the cache."""
    [row] = token_rows([receipt("run:1", 32, 10588, cache=732501)])
    assert (row["input"], row["cache"], row["output"]) == (732533, 732501, 10588)
    assert token_total([row])["total"] == 743121


@pytest.mark.parametrize(("provider", "cache", "meter", "whole", "short"), [
    ("claude-sub", 4000, {}, 9000, True),       # less than the input: the numbers alone would hide it
    ("claude-sub", 5000, {}, 10000, True),
    ("claude-sub", 0, {}, 5000, True),          # the writes are still not known
    ("claude-sub", 4000, {"cache_write": 300}, 9300, False),
    ("claude-sub", 4000, {"cache_write": 300, "cache_in_input": False}, 9300, False),
    ("claude-sub", 4000, {"cache_in_input": True}, 5000, False),   # the mark of the Broker wins
    ("claude-sub", 7000, {"cache_in_input": None}, 7000, True),    # attempts of both kinds in one sum
    ("codex-sub", 5000, {}, 5000, False),
    ("broker", 5000, {}, 5000, False),          # an older receipt has only the numbers
    ("broker", 5001, {}, 10001, True),
])
def test_one_rule_for_the_input(provider, cache, meter, whole, short):
    [row] = token_rows([receipt("run:1", 5000, 10, provider=provider, cache=cache, **meter)])
    assert (row["input"], row["cache"], row["input_min"]) == (whole, cache, short)
    assert (token_total([row])["total"], token_total([row])["input_min"]) == (whole + 10, short)


def test_unknown_counters_are_not_zero():
    lost, zero = receipt("run:1", counted=False), receipt("run:2")
    [row] = token_rows([lost])
    assert (row["calls"], row["counted"], row["input"]) == (1, 0, None)
    assert token_total([row])["total"] is None and token_total([])["total"] is None
    assert token_total(token_rows([lost, zero])) | {"model_ms": None} == {
        "calls": 2, "counted": 1, "failed": 0, "input": 0, "cache": None, "output": 0, "usd": None,
        "model_ms": None, "uncertain": False, "input_min": False, "total": 0}


def test_models_accounts_and_billing_are_kept_apart():
    rows = token_rows([
        receipt("run:1", 5, 1, served="model-a", billing_type="subscription", account="first"),
        receipt("run:2", 6, 1, served="model-b", billing_type="subscription", account="first"),
        receipt("run:3", 7, 1, served="model-b", billing_type="paid", billed_usd=0.5, account="second"),
    ])
    assert [(r["model"], r["account"], r["billing"], r["usd"]) for r in rows] == [
        ("model-a", "first", "subscription", None), ("model-b", "first", "subscription", None),
        ("model-b", "second", "paid", 0.5)]


def test_stages_and_a_repeat_after_a_refusal():
    rows = token_rows([
        receipt("job:1", 1, 1, operation="media_vision", agent=None), receipt("job:2", 1, 1, operation="office.pm", agent="pm"),
        receipt("run:1", 1, 1, success=False), receipt("run:2", 1, 1, minutes=9),
        receipt("job:3", 1, 1, operation="office-qa", agent="otk", timed=True)], NOW)
    assert [(r["stage"], r["agent"]) for r in rows] == [
        ("intake", "Анализ изображений"), ("pm", "Менеджер проекта"), ("work", "Claude, сервер"),
        ("rework", "Claude, сервер"), ("qa", "ОТК")]
    assert [r["failed"] for r in rows] == [0, 0, 1, 0, 0]
    assert [r["model_ms"] for r in rows] == [None, None, None, None, 1500]  # a run is timed with its queue
