"""Reported runs of app sessions in the plan and fact of cards: known time once, the unknown never zero."""
from __future__ import annotations

import pytest
from console_kit import client, console_app
from dashboard.console.card_sessions import WorkSpan, agent_time
from dashboard.console.task_effort import task_effort
from test_office_accounting import (  # noqa: F401
    PATH,
    ago,
    card,
    event,
    office,
    one,
    run,
    told,
    usage,
)
from vera_shared.db.engine import get_session

pytestmark = pytest.mark.asyncio
STEP = 10_000  # explicit ids stay apart from the automatic ones


def session(task_id: str, number: int, began: float, ended: float | None = None, *, instance: str = "li-1",
            stage: str = "work", parts: int = 1) -> list:
    start = event(task_id, began, "metadata_updated", "dot",
                  session_run={"state": "start", "stage": stage, "instance": instance})
    start.id = number * STEP
    if ended is None:
        return [start]
    return [start, event(task_id, ended, "metadata_updated", "dot", session_run={
        "state": "stop", "run_id": start.id, "instance": instance, "usage": [{}] * parts})]


def paid(task_id: str, number: int, minutes: float, tokens: tuple[int, int] = (100, 10), **meter):
    return usage(f"session:{number * STEP}:0", minutes, "office-session", tokens, **{
        "agent": "dot", "room": "main", "task": task_id, "counted": True, "stage": "work",
        "billing_type": "subscription", "served": "model-a", **meter})


def claimed(task_id: str = "T", minutes: float = 60, instance: str = "li-1"):
    return event(task_id, minutes, "claimed", "dot", instance_id=instance)


async def test_a_closed_run_is_confirmed_work(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 50, 20), event("T", 0, "done"), paid("T", 1, 20, cache=60)],
                     estimate_hours=1.0)
    assert data["missing"] == [] and "spans" not in data
    assert data["work"] == {"seconds": 1800, "partial": False,
                            "rows": [{"agent": "DOT", "stage": "work", "seconds": 1800}]}
    assert {p["id"]: p["seconds"] for p in data["parts"]} == {"work": 1800, "held": 1800}
    assert data["deviation_seconds"] == -1800
    tokens = data["tokens"]
    assert (tokens["input"], tokens["cache"], tokens["output"], tokens["total"], tokens["partial"]) == (
        100, 60, 10, 110, False)
    assert [(r["agent"], r["billing"], r["usd"]) for r in tokens["rows"]] == [("DOT", "subscription", None)]


async def test_a_start_without_an_end_is_not_work(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 50), event("T", 0, "done")])
    assert data["missing"] == [{"kind": "session", "agent": "DOT"}]
    assert data["work"] == {"seconds": None, "partial": True, "rows": []}


async def test_one_open_run_keeps_the_closed_ones_partial(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 50, 40), *session("T", 2, 30), event("T", 0, "done"),
                      paid("T", 1, 40)])
    assert data["missing"] == [{"kind": "session", "agent": "DOT"}]
    assert data["work"]["seconds"] == 600 and data["work"]["partial"] and data["tokens"]["partial"]


async def test_another_silent_session_of_the_agent_stays_missing(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 50, 40), claimed("T", 30, "li-2"), event("T", 0, "done"),
                      paid("T", 1, 40)])
    assert data["missing"] == [{"kind": "session", "agent": "DOT"}] and data["work"]["seconds"] == 600


@pytest.mark.parametrize("parts", [0, 1, 2])
async def test_a_run_without_all_its_receipts_has_unknown_tokens(office, parts):  # noqa: F811
    rows = [paid("T", 1, 20)] if parts == 2 else []
    data = await one([claimed(), *session("T", 1, 50, 20, parts=parts), event("T", 0, "done"), *rows])
    assert data["missing"] == [{"kind": "usage", "count": 1}]
    assert data["work"]["partial"] is False and data["tokens"]["partial"]
    assert data["tokens"]["total"] == (110 if rows else None)


async def test_a_reported_zero_is_a_zero(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 50, 20), event("T", 0, "done"), paid("T", 1, 20, (0, 0))])
    assert data["missing"] == [] and (data["tokens"]["total"], data["tokens"]["partial"]) == (0, False)


async def test_a_broker_run_and_a_session_of_one_agent_are_counted_once(office):  # noqa: F811
    data = await one([claimed(), *run("T", 1, 50, 21, (48, 22), agent="dot"), *session("T", 1, 40, 10),
                      event("T", 0, "done")])
    assert data["work"]["seconds"] == (48 - 10) * 60


async def test_time_and_tokens_stay_in_the_stage_where_the_run_began(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 50, 20), event("T", 30, "qa_rejected"), *session("T", 2, 18, 16),
                      *session("T", 3, 14, 12, stage="qa"), event("T", 0, "done"), paid("T", 1, 20),
                      paid("T", 2, 16), paid("T", 3, 12, stage="qa")])
    assert {r["stage"]: r["seconds"] for r in data["work"]["rows"]} == {"work": 1800, "rework": 120, "qa": 120}
    assert [r["stage"] for r in data["tokens"]["rows"]] == ["work", "rework", "qa"]


async def test_a_session_on_two_cards_is_one_union_and_a_personal_card_is_apart(office):  # noqa: F811
    async with get_session() as db:
        db.add_all([card("T-a"), card("T-b"), card("T-c"), card("T-home", personal=True)])
        await db.flush()
        for number, (key, began, ended, instance) in enumerate((
                ("T-a", 50, 20, "li-1"), ("T-b", 40, 10, "li-1"), ("T-c", 50, 20, "li-2"),
                ("T-home", 90, 60, "li-1")), 1):
            db.add_all([claimed(key, 95, instance), *session(key, number, began, ended, instance=instance),
                        event(key, 5, "done"), paid(key, number, ended, (number * 100, 10))])
    async with client(console_app()) as owner:
        data = (await owner.get(PATH)).json()
        alone = (await owner.get(PATH, params={"project": "Личные карточки"})).json()
    assert (data["cards"], data["personal"]) == (3, 1)
    assert data["work"] == {"seconds": 4200, "partial_cards": 0, "agents": [{"agent": "DOT", "seconds": 4200}]}
    assert next(m for m in data["metrics"] if m["id"] == "work")["p50"] == 1800
    assert data["tokens"]["input"] == 600
    assert next(m for m in data["metrics"] if m["id"] == "tokens") == {
        "id": "tokens", "p50": 310, "p95": 310, "known": 1, "total": 3}  # only T-c is sure
    assert (data["tokens"]["uncertain_cards"], data["tokens"]["partial_cards"]) == (2, 0)
    assert told(alone) == [] and alone["work"] == {"seconds": None, "partial_cards": 0, "agents": []}


@pytest.mark.parametrize(("second", "missing"), [
    ([], [{"kind": "session", "agent": "DOT"}]), ([(2, 25, 10)], [])])
async def test_every_holding_needs_its_own_report(office, second, missing):  # noqa: F811
    reports = [row for number, began, ended in second
               for row in (*session("T", number, began, ended), paid("T", number, ended))]
    data = await one([claimed(), *session("T", 1, 55, 40), paid("T", 1, 40), event("T", 35, "released", "dot"),
                      claimed("T", 30), *reports, event("T", 0, "done")])
    assert data["missing"] == missing
    assert data["work"]["partial"] is data["tokens"]["partial"] is bool(missing)


@pytest.mark.parametrize(("began", "missing"), [(140, []), (100, [{"kind": "session", "agent": "DOT"}])])
async def test_a_first_run_long_after_the_taking_does_not_cover_it(office, began, missing):  # noqa: F811
    data = await one([claimed(minutes=200), *session("T", 1, began, 99), paid("T", 1, 99), event("T", 0, "done")],
                     estimate_hours=1.0, created_at=ago(210))
    assert data["missing"] == missing
    assert (data["deviation_seconds"] is None) is bool(missing)


async def test_a_card_taken_through_office_accept_is_reported(office):  # noqa: F811
    taken = event("T", 60, "claimed", "dot", via="office_accept", offer_id="offer-1", offer_epoch=1,
                  executor_id="li-1", round=1)
    data = await one([taken, *session("T", 1, 50, 20), paid("T", 1, 20), event("T", 0, "done")])
    assert data["missing"] == [] and data["work"]["partial"] is False


async def test_only_the_rows_with_shared_tokens_are_uncertain(office):  # noqa: F811
    async with get_session() as db:
        db.add_all([card("T-a"), card("T-b")])
        await db.flush()
        for number, (key, began, ended) in enumerate((("T-a", 50, 20), ("T-b", 40, 10)), 1):
            db.add_all([claimed(key, 95), *session(key, number, began, ended), event(key, 5, "done"),
                        paid(key, number, ended)])
        db.add(usage("job:1", 90, "office.pm", agent="pm", room="main", task="T-a", counted=True, served="model-p",
                     billing_type="paid", billed_usd=0.1))
        await db.flush()
        assert (await task_effort(db, "main", "T-a", ago(0)))["tokens_uncertain"] is True
    async with client(console_app()) as owner:
        tokens = (await owner.get(PATH)).json()["tokens"]
        alone = (await owner.get(PATH, params={"stage": "pm"})).json()["tokens"]
    assert {r["stage"]: r["uncertain"] for r in tokens["stages"]} == {"work": True, "pm": False}
    assert {r["billing"]: r["uncertain"] for r in tokens["billing"]} == {"subscription": True, "paid": False}
    assert {r["model"]: r["uncertain"] for r in tokens["models"]} == {"model-a": True, "model-p": False}
    assert tokens["uncertain"] is True and alone["uncertain"] is False


async def test_a_rebind_of_the_same_instance_is_the_same_holding(office):  # noqa: F811
    data = await one([claimed(), *session("T", 1, 55, 40), paid("T", 1, 40),
                      event("T", 30, "rebind", "dot", to_instance="li-1"), event("T", 0, "done")])
    assert data["missing"] == [] and data["work"] == {
        "seconds": 900, "partial": False, "rows": [{"agent": "DOT", "stage": "work", "seconds": 900}]}


@pytest.mark.parametrize(("neighbour", "shared"), [
    ({"began": 40, "ended": 10}, True),
    ({"began": 40, "ended": 10, "parts": 0}, False),
    ({"began": 20, "ended": 10}, False),
    ({"began": 40, "ended": 10, "instance": "li-2"}, False)])
async def test_tokens_of_overlapping_runs_on_two_cards_are_uncertain(office, neighbour, shared):  # noqa: F811
    async with get_session() as db:
        db.add(card("T-home", personal=True))
    data = await one([claimed(), *session("T", 1, 50, 20), paid("T", 1, 20), event("T", 0, "done"),
                      *session("T-home", 2, **neighbour)])
    assert data["missing"] == ([{"kind": "overlap", "count": 1}] if shared else [])
    assert (data["tokens"]["uncertain"], data["tokens"]["partial"], data["tokens"]["total"]) == (shared, False, 110)
    assert data["work"]["partial"] is False and "T-home" not in str(data)


async def test_the_broker_adds_only_what_no_session_covers():
    def span(session_id: str | None, began: float, ended: float) -> WorkSpan:
        return WorkSpan("DOT", "work", session_id, ago(began), ago(ended))

    assert agent_time([span(None, 60, 30), span("a", 40, 20), span("b", 40, 20)]) == [
        {"agent": "DOT", "seconds": (20 + 20 + 20) * 60}]
    assert agent_time([]) == []
