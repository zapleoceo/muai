"""A holding is complete only when marked work covers it. All data is synthetic."""
from __future__ import annotations

import pytest
from dashboard.console.card_coverage import Holding, cover
from dashboard.console.office_telemetry_work import WorkRun
from test_card_sessions import claimed, paid, session
from test_office_accounting import (  # noqa: F401
    ago,
    card,
    event,
    office,
    one,
    run,
    usage,
)
from vera_shared.db.engine import get_session

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("office")]
SESSION, UNMARKED = ({"kind": kind, "agent": "DOT"} for kind in ("session", "unmarked"))


def held(seconds: int, marked: int | None, waited: int, unmarked: int | None, at_least: bool = False) -> dict:
    return {"seconds": seconds, "marked": marked, "waited": waited, "unmarked": unmarked, "at_least": at_least}


async def report(*rows, start: float = 60, **fields) -> dict:
    return await one([claimed(minutes=start), *rows], estimate_hours=1.0, created_at=ago(start), **fields)


def full(data: dict) -> bool:
    """Work, tokens and the comparison with the plan agree on whether the time is complete."""
    states = {not data["work"]["partial"], not data["tokens"]["partial"], data["deviation_seconds"] is not None}
    assert len(states) == 1
    return states.pop()


@pytest.mark.parametrize("began", [361, 302, 60])
async def test_a_short_report_does_not_cover_hours_of_silence(began):
    """27 seconds at once, 59 minutes after the taking and five hours after it."""
    data = await report(*session("T", 1, began, began - 0.45), paid("T", 1, began - 0.45), event("T", 0, "done"), start=361)
    assert data["missing"] == [UNMARKED] and not full(data)
    assert data["work"]["seconds"] == 27 and data["holding"] == held(21660, 27, 0, 21633)


async def test_a_fully_marked_holding_is_complete():
    data = await report(*session("T", 1, 59.5, 0.25), paid("T", 1, 0.25), event("T", 0, "done"))
    assert data["missing"] == [] and full(data) and data["holding"] == held(3600, 3555, 0, 45)


async def test_overlapping_runs_are_one_interval():
    data = await report(*session("T", 1, 60, 30), *run("T", 7, 40, 5, (40, 10), agent="dot"), paid("T", 1, 30),
                        event("T", 5, "done"))
    assert data["holding"] == held(3300, 3000, 300, 0) and not data["work"]["partial"]


async def test_pauses_between_runs_add_up():
    rows = [row for n, began in enumerate((60, 40, 20), 1)
            for row in (*session("T", n, began, began - 19.5), paid("T", n, began - 19.5))]
    data = await report(*rows, event("T", 0, "done"))
    assert data["missing"] == [UNMARKED] and data["holding"] == held(3600, 3510, 0, 90)


@pytest.mark.parametrize(("ended", "complete"), [(0, True), (20, False)])
async def test_each_of_two_holdings_is_covered_by_its_own_runs(ended, complete):
    data = await report(*session("T", 1, 60, 50), paid("T", 1, 50), event("T", 50, "released", "dot"),
                        claimed("T", 30, "li-2"), *session("T", 2, 30, ended, instance="li-2"), paid("T", 2, ended),
                        event("T", 0, "done"))
    assert full(data) is complete and data["missing"] == ([] if complete else [UNMARKED])
    assert data["holding"] == held(2400, 600 + (30 - ended) * 60, 0, ended * 60)


async def test_runs_of_another_session_or_card_cover_nothing():
    async with get_session() as db:
        db.add(card("T-b"))
        await db.flush()
        db.add_all(session("T-b", 3, 60, 0))
    data = await report(*session("T", 1, 60, 0, instance="li-2"), event("T", 0, "done"))
    assert data["missing"][0] == SESSION and data["holding"] == held(3600, None, 0, 3600)


def broker(number: int, began: float, ended: float) -> list:
    """A run of the Broker names the agent, never the registration that sent it."""
    return [*run("T", number, began, ended, (began, ended), agent="dot"),
            usage(f"run:{number}", ended, agent="dot", task="T", counted=True)]


def second_registration(released: bool) -> list:
    """li-2 takes the card over from li-1, or claims it after a return."""
    if released:
        return [event("T", 30.5, "released", "dot"), claimed("T", 30, "li-2")]
    return [event("T", 30, "rebind", "dot", to_instance="li-2")]


@pytest.mark.parametrize(("released", "first"), [(False, 1800), (True, 1770)])
async def test_one_run_without_a_session_never_completes_two_holdings(released, first):
    """Only the holding in which the run was sent is known to be its own, the other one stays partial."""
    data = await report(*second_registration(released), *broker(7, 60, 0), event("T", 0, "done"))
    assert data["missing"] == [UNMARKED] and not full(data)
    assert data["holding"] == held(first + 1800, first, 0, 1800)


@pytest.mark.parametrize("released", [False, True])
async def test_each_registration_is_covered_by_the_run_sent_in_its_holding(released):
    data = await report(*second_registration(released), *broker(7, 60, 30.5), *broker(8, 30, 0), event("T", 0, "done"))
    assert data["missing"] == [] and full(data)


def taken_again(kind: str) -> list:
    """The same registration loses the card and claims it again."""
    return [event("T", 30.5, kind, "dot" if kind == "released" else None), claimed("T", 30)]


@pytest.mark.parametrize(("kind", "holding"), [("released", held(3570, 1770, 0, 1800)),
                                             ("lease_expired", held(1800, None, 0, 1800, at_least=True))])
async def test_a_run_of_the_same_session_does_not_cover_its_next_holding(kind, holding):
    data = await report(*taken_again(kind), *session("T", 1, 60, 0), paid("T", 1, 0), event("T", 0, "done"))
    assert not full(data) and data["missing"] == [SESSION] and data["holding"] == holding


@pytest.mark.parametrize("named", ["li-1", None])
async def test_a_run_covers_only_the_holding_in_which_it_began(named):
    began, again, end = ago(60), ago(30), ago(0)
    whole = WorkRun("DOT", "session", began, ((began, end),), session=named)
    first, second = (cover(Holding("DOT", "li-1", *span), [whole], []) for span in ((began, again), (again, end)))
    assert first.full and not second.reported and second.unmarked == end - again


async def test_a_new_run_covers_the_next_holding_of_the_same_session():
    data = await report(*taken_again("released"), *session("T", 1, 60, 30.5), paid("T", 1, 30.5),
                        *session("T", 2, 30, 0), paid("T", 2, 0), event("T", 0, "done"))
    assert data["missing"] == [] and full(data) and data["holding"] == held(3570, 3570, 0, 0)


async def test_an_open_run_is_not_marked_work():
    data = await report(*session("T", 1, 60, 40), paid("T", 1, 40), *session("T", 2, 40), status="in_progress",
                        lease_until=ago(-30))
    assert data["missing"] == [SESSION] and not full(data) and data["holding"] == held(3600, 1200, 0, 2400)


@pytest.mark.parametrize(("until", "unmarked"), [(1800, 0), (600, 1200)])
async def test_only_a_declared_wait_is_not_unmarked(until, unmarked):
    data = await report(*session("T", 1, 60, 30), paid("T", 1, 30), event("T", 30, "waiting", "dot", until_seconds=until),
                        event("T", 0, "done"))
    assert full(data) is not bool(unmarked) and data["holding"] == held(3600, 1800, 1800 - unmarked, unmarked)


async def test_the_review_is_a_wait_and_the_rollout_is_not():
    data = await report(*session("T", 1, 60, 40), paid("T", 1, 40), event("T", 40, "qa_submitted", "dot"),
                        event("T", 20, "qa_passed", "otk"), event("T", 0, "done"))
    assert data["missing"] == [UNMARKED] and data["holding"] == held(3600, 1200, 1200, 1200)


async def test_no_report_is_unknown_and_not_zero():
    data = await report(event("T", 0, "done"))
    assert data["missing"] == [SESSION] and data["work"]["seconds"] is None
    assert data["holding"] == held(3600, None, 0, 3600)


async def test_a_lost_lease_leaves_an_unknown_tail():
    """The journal does not keep when the lease ran out, only when the watchdog noticed it."""
    data = await report(*session("T", 1, 60, 30), paid("T", 1, 30), event("T", 5, "lease_expired", None),
                        event("T", 0, "done"))
    assert data["missing"] == [UNMARKED] and data["holding"] == held(1800, 1800, 0, None, at_least=True)


async def test_a_card_nobody_took_has_no_holding():
    data = await one([event("T", 0, "done")])
    assert data["holding"] is None and data["missing"] == []
