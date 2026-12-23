"""vera_shared.knowledge.facts — статусы, версии, откат и отзыв с производными."""
from __future__ import annotations

from datetime import datetime

import pytest
from vera_shared.knowledge.facts import (
    BadTransition,
    Fact,
    FactStatus,
    NotAFact,
    move,
    require_fact,
    retract_source,
    revise,
    rollback,
)
from vera_shared.knowledge.queue import SourceRef

SRC = SourceRef("gmail", "dima", "m-1", "r1")


def _fact(attribute: str = "rent", value: str = "900", source: SourceRef = SRC,
          derived: tuple[str, ...] = ()) -> Fact:
    return Fact(entity_id="project:veranda", attribute=attribute, value=value, unit="USD", author="landlord",
                source=source, valid_from=datetime(2027, 1, 1), derived_from=derived)


@pytest.mark.parametrize("kind", ["plan", "Inference", " intent "])
def test_plans_and_inferences_are_not_facts(kind):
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
    history = revise([first], "950", SourceRef("gmail", "dima", "m-1", "r2"))
    assert [f.status for f in history] == [FactStatus.SUPERSEDED, FactStatus.PROPOSED]
    assert history[-1].value == "950" and history[-1].fact_id == first.fact_id
    back = rollback(history)
    assert back[-1].value == "900" and back[-1].status is FactStatus.PROPOSED
    assert [f.value for f in back if f.status is FactStatus.SUPERSEDED] == ["900", "950"]


def test_rollback_needs_a_previous_version_and_never_revives_retracted():
    with pytest.raises(BadTransition):
        rollback([_fact()])
    history = revise([_fact()], "950", SourceRef("gmail", "dima", "m-1", "r2"))
    history[-1] = move(history[-1], FactStatus.RETRACTED)
    with pytest.raises(BadTransition):
        rollback(history)


def test_retraction_invalidates_derived_chain_only():
    base = _fact()
    other = _fact(attribute="deposit", source=SourceRef("telegram", "dima", "t-9", "r1"))
    derived = _fact(attribute="yearly_rent", source=SourceRef("wiki", None, "calc-1", "r1"), derived=(base.fact_id,))
    second = _fact(attribute="budget", source=SourceRef("wiki", None, "calc-2", "r1"), derived=(derived.fact_id,))
    facts = {f.fact_id: f for f in (base, other, derived, second)}
    out, hit = retract_source(facts, SourceRef("gmail", "dima", "m-1", "any"))
    assert hit == {base.fact_id, derived.fact_id, second.fact_id}
    assert out[other.fact_id].status is FactStatus.PROPOSED
    assert all(out[fid].status is FactStatus.RETRACTED for fid in hit)


def test_retraction_of_unknown_event_changes_nothing():
    facts = {_fact().fact_id: _fact()}
    out, hit = retract_source(facts, SourceRef("gmail", "vera", "m-1", "r1"))
    assert hit == set() and out == facts
