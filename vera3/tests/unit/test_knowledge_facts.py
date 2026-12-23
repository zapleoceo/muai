"""vera_shared.knowledge.facts — статусы, версии, откат и отзыв с производными."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime

import pytest
from vera_shared.knowledge.facts import (
    BadTransition,
    Evidence,
    Fact,
    FactStatus,
    NotAFact,
    SourceUnavailable,
    StaleRevision,
    WrongEvent,
    evidence_of,
    move,
    require_fact,
    retract_source,
    revise,
    rollback,
    stale_derived,
    unconfirmed_basis,
)
from vera_shared.knowledge.queue import Change, Mutation, SourceRef

SRC = SourceRef("gmail", "dima", "m-1", "r1")
R2 = Mutation(SourceRef("gmail", "dima", "m-1", "r2"), Change.CHANGED, 2)


def _fact(attribute: str = "rent", value: str = "900", source: SourceRef = SRC,
          derived: tuple[Evidence, ...] = ()) -> Fact:
    return Fact(entity_id="project:veranda", attribute=attribute, value=value, unit="USD", author="landlord",
                source=source, valid_from=datetime(2027, 1, 1), derived_from=derived)


@pytest.mark.parametrize("kind", ["plan", "Inference", " intent ", "forecast", ""])
def test_plans_inferences_and_unknown_kinds_are_not_facts(kind):
    with pytest.raises(NotAFact):
        require_fact(kind)


def test_observation_is_a_fact():
    require_fact("observation")


def test_status_moves_and_terminal_states():
    confirmed = move(_fact(), FactStatus.CONFIRMED)
    assert confirmed.status is FactStatus.CONFIRMED and confirmed.version == 2
    retracted = move(confirmed, FactStatus.RETRACTED)
    with pytest.raises(BadTransition):
        move(retracted, FactStatus.CONFIRMED)


def test_revision_keeps_id_and_history_then_rolls_back():
    first = _fact()
    history = revise([first], "950", R2)
    assert [f.status for f in history] == [FactStatus.SUPERSEDED, FactStatus.PROPOSED]
    assert history[-1].value == "950" and history[-1].fact_id == first.fact_id
    back = rollback(history, lambda ref: True)
    assert back[-1].value == "900" and back[-1].status is FactStatus.PROPOSED
    assert [f.value for f in back if f.status is FactStatus.SUPERSEDED] == ["900", "950"]


def test_rollback_needs_a_previous_version_and_never_revives_retracted():
    with pytest.raises(BadTransition):
        rollback([_fact()], lambda ref: True)
    history = revise([_fact()], "950", R2)
    history[-1] = move(history[-1], FactStatus.RETRACTED)
    with pytest.raises(BadTransition):
        rollback(history, lambda ref: True)


def test_retraction_invalidates_derived_chain_only():
    base = _fact()
    other = _fact(attribute="deposit", source=SourceRef("telegram", "dima", "t-9", "r1"))
    derived = _fact(attribute="yearly_rent", source=SourceRef("wiki", None, "calc-1", "r1"), derived=(evidence_of(base),))
    second = _fact(attribute="budget", source=SourceRef("wiki", None, "calc-2", "r1"), derived=(evidence_of(derived),))
    facts = {f.fact_id: f for f in (base, other, derived, second)}
    out, hit = retract_source(facts, Mutation(SourceRef("gmail", "dima", "m-1", "any"), Change.RETRACTED, 2))
    assert hit == {base.fact_id, derived.fact_id, second.fact_id}
    assert out[other.fact_id].status is FactStatus.PROPOSED
    assert all(out[fid].status is FactStatus.RETRACTED for fid in hit)


def test_retraction_of_unknown_event_changes_nothing():
    facts = {_fact().fact_id: _fact()}
    out, hit = retract_source(facts, Mutation(SourceRef("gmail", "vera", "m-1", "r1"), Change.RETRACTED, 2))
    assert hit == set() and out == facts


def test_revise_rejects_other_event_and_stale_mutation_and_repeats_are_idempotent():
    history = revise([_fact()], "950", R2)
    assert revise(history, "950", R2) == history
    with pytest.raises(StaleRevision):
        revise(history, "990", R2)
    with pytest.raises(WrongEvent):
        revise(history, "950", Mutation(SourceRef("gmail", "dima", "m-2", "r3"), Change.CHANGED, 3))
    back = rollback(history, lambda ref: True)
    assert revise(back, "950", R2) == back


def test_source_can_return_to_an_earlier_revision():
    history = revise(revise([_fact()], "950", R2), "900", Mutation(SRC, Change.CHANGED, 3))
    assert [f.value for f in history] == ["900", "950", "900"] and history[-1].seq == 3


def test_rollback_does_not_revive_unavailable_source():
    with pytest.raises(SourceUnavailable):
        rollback(revise([_fact()], "950", R2), lambda ref: ref.revision != "r1")


def test_only_reappeared_event_continues_after_retraction():
    gone = [move(_fact(), FactStatus.RETRACTED)]
    with pytest.raises(BadTransition):
        revise(gone, "950", Mutation(R2.ref, Change.CHANGED, 3))
    with pytest.raises(BadTransition):
        revise([_fact()], "950", Mutation(R2.ref, Change.RETRACTED, 3))
    again = revise(gone, "950", Mutation(R2.ref, Change.NEW, 3))
    assert [f.status for f in again] == [FactStatus.RETRACTED, FactStatus.PROPOSED]


def test_derived_goes_stale_when_evidence_revision_changes_but_not_on_confirm():
    base = _fact()
    calc = _fact("yearly_rent", source=SourceRef("wiki", None, "calc-1", "r1"), derived=(evidence_of(base),))
    top = _fact("budget", source=SourceRef("wiki", None, "calc-2", "r1"), derived=(evidence_of(calc),))
    facts = {f.fact_id: f for f in (base, calc, top)}
    assert stale_derived(facts | {base.fact_id: move(base, FactStatus.CONFIRMED)}) == set()
    assert stale_derived(facts | {base.fact_id: revise([base], "950", R2)[-1]}) == {calc.fact_id, top.fact_id}
    assert stale_derived({calc.fact_id: calc}) == {calc.fact_id}


def test_late_retraction_keeps_the_newer_version():
    reborn = revise([move(_fact(), FactStatus.RETRACTED)], "950", Mutation(R2.ref, Change.NEW, 3))[-1]
    facts = {reborn.fact_id: reborn}
    assert retract_source(facts, Mutation(SRC, Change.RETRACTED, 2)) == (facts, set())
    assert retract_source(facts, Mutation(SRC, Change.RETRACTED, 4))[1] == {reborn.fact_id}
    with pytest.raises(ValueError, match="not a retraction"):
        retract_source(facts, R2)


@pytest.mark.parametrize("status", [FactStatus.DISPUTED, FactStatus.PROPOSED])
def test_conclusion_on_unconfirmed_evidence_is_flagged_through_the_chain(status):
    base = _fact()
    calc = _fact("yearly_rent", source=SourceRef("wiki", None, "calc-1", "r1"), derived=(evidence_of(base),))
    top = _fact("budget", source=SourceRef("wiki", None, "calc-2", "r1"), derived=(evidence_of(calc),))
    good = {f.fact_id: move(f, FactStatus.CONFIRMED) for f in (base, calc, top)}
    assert unconfirmed_basis(good) == set()
    shaky = good | {base.fact_id: replace(good[base.fact_id], status=status)}
    assert unconfirmed_basis(shaky) == {calc.fact_id, top.fact_id}
    assert stale_derived(shaky) == set()
