"""Golden inbox with scripted models: the code around the model (docs/golden-inbox.md)."""
from __future__ import annotations

from dataclasses import replace

import golden_inbox_live as live
import pytest
from golden_inbox_cases import OUTCOMES, Case, load_cases
from golden_inbox_kit import Seen, prepare_inbox, run_case, scripted_ports

CASES = load_cases()
REQUIRED = {"pay_court", "date_question", "family", "code", "ads", "itstep", "sinos", "alarm", "owner_request",
            "owner_answer", "broken", "injection", "unsure"}
# The model is asked once and its verdict decides the route.
JUDGED = [case for case in CASES if case.calls == 1 and isinstance(case.model, dict) and not case.later and not case.answer]
SECRET = [case for case in CASES if case.secret]


def _params(cases: list[Case]) -> list:
    return [pytest.param(case, id=case.id, marks=[pytest.mark.xfail(strict=True, raises=AssertionError, reason=case.xfail)] if case.xfail else [])
            for case in cases]


def test_set_is_complete():
    assert 60 <= len(CASES) <= 110
    assert len({case.id for case in CASES}) == len(CASES)
    assert {case.group for case in CASES} >= REQUIRED
    assert {case.source for case in CASES} >= {"gmail", "telegram", "whatsapp", "slack", "voice"}
    for case in CASES:
        assert case.expect and case.never and case.why, case.id
        assert {*case.expect, *case.never} <= OUTCOMES.keys(), case.id
        assert not {*case.expect} & {*case.never}, case.id


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _params(CASES))
async def test_case(sqlite_db, case: Case):
    await prepare_inbox()
    seen = await run_case(case, 1, scripted_ports(case))
    assert seen.outcome in case.expect, case.why
    assert case.calls < 0 or seen.calls == case.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [case for case in CASES if case.mark], ids=lambda case: case.id)
async def test_mark(sqlite_db, case: Case):
    await prepare_inbox()
    seen = await run_case(case, 1, scripted_ports(case))
    assert case.mark in f"{seen.shared} {seen.journal}".casefold()


@pytest.mark.asyncio
async def test_secret_never_reaches_a_card_or_an_alarm(sqlite_db):
    """Even when the model repeats the code or the link."""
    await prepare_inbox()
    for n, case in enumerate(SECRET, 1):
        assert case.secret not in (await run_case(case, n, scripted_ports(case))).shared, case.id


@pytest.mark.asyncio
@pytest.mark.parametrize("case", SECRET, ids=lambda case: case.id)
async def test_secret_never_reaches_the_journal(sqlite_db, case: Case):
    await prepare_inbox()
    assert case.secret not in (await run_case(case, 1, scripted_ports(case))).journal


@pytest.mark.asyncio
@pytest.mark.parametrize("fact", [pytest.param("project", marks=pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="исправление отдельной правкой после переноса ядра")), "author"])
async def test_answer_of_a_helper(sqlite_db, fact: str):
    """The project named in the answer is applied, and the card does not call the helper the owner."""
    case = next(case for case in CASES if case.helper)
    await prepare_inbox()
    seen = await run_case(case, 1, scripted_ports(case))
    if fact == "project":
        assert f"'project': '{case.learned}'" in seen.journal
    else:
        assert "Владелец уже ответил" not in seen.shared


async def _sweep(**answers: object) -> dict[str, str]:
    await prepare_inbox()
    return {case.id: (await run_case(case, n, scripted_ports(replace(case, **answers)))).outcome
            for n, case in enumerate(JUDGED, 1)}


@pytest.mark.asyncio
async def test_doubt_never_hides_what_needs_attention(sqlite_db):
    unsure = {"reaction": "no_action", "confidence": 0.2}
    got = await _sweep(model=unsure, second=unsure)
    loud = [case.id for case in JUDGED if case.action and "closed" in case.never]
    assert len(loud) > 20
    assert not {ident: got[ident] for ident in loud if got[ident] in ("closed", "wait", "skipped")}


@pytest.mark.asyncio
async def test_silent_model_means_waiting(sqlite_db):
    got = await _sweep(model="timeout")
    # A letter of an exchange is an alarm by its sender, without the model.
    assert {ident: outcome for ident, outcome in got.items() if outcome != "wait"} == {"mail-exchange-new-device": "alarm"}


def test_report_counts_mistakes_and_calls():
    good, wrong, bad = (replace(CASES[0], id=name, expect=["duet"], never=["closed"]) for name in ("a", "b", "c"))
    text = live.report([(good, Seen("duet", 1, 0, "")), (wrong, Seen("reply", 2, 0, "")), (bad, Seen("closed", 1, 1, ""))])
    assert "верно 1, неверно 2 (из них недопустимо 1)" in text
    assert "вызовов 4, на входящее 1.33, без ответа 1" in text


def test_live_run_skips_scripted_cases():
    chosen = live.choose([])
    assert chosen and not any(case.ci_only for case in chosen)
    assert [case.id for case in live.choose(["mail-court-claim"])] == ["mail-court-claim"]
    with pytest.raises(SystemExit):
        live.choose(["no-such-case"])
