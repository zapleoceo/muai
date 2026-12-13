"""Сторож карточек: чистые правила и разбор ссылок на PR (время и статусы — аргументами)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from vera_shared.office.janitor.prs import PrRef, PrStatus, find_prs, known_repos
from vera_shared.office.janitor.rules import (
    PROPOSE_CLOSE,
    RETURN_TO_POOL,
    SET_WAITING,
    CardFacts,
    decide,
    has_marks,
    is_candidate,
)

NOW = datetime(2026, 12, 13, 12, 0)
REPOS = known_repos("zapleoceo/muai,zapleoceo/sim")
MUAI_141, SIM_293 = PrRef("zapleoceo/muai", 141), PrRef("zapleoceo/sim", 293)
DEPLOYED = PrStatus(merged=True, deployed=True, merge_sha="b2c82243" * 5,
                    deploy_run_url="https://github.com/zapleoceo/muai/actions/runs/1")
MERGED_ONLY = PrStatus(merged=True, deployed=False, merge_sha="ab" * 20)
OPEN_PR = PrStatus(merged=False, deployed=False)


def card(**over) -> CardFacts:
    base = {"room": "main", "task_id": "t1", "status": "open", "state": "unassigned",
            "holder": None, "fencing_token": 1, "lease_until": None,
            "updated_at": NOW - timedelta(hours=8), "last_progress_at": None,
            "waiting_until": None, "attested": False, "texts": (), "prs": ()}
    return CardFacts(**(base | over))


def test_pr_refs_from_urls_and_known_short_names_only():
    texts = ["влит https://github.com/zapleoceo/muai/pull/141 и sim#293",
             "голый #138 и чужой other#5 и Muai#141 ещё раз", "x/sim#7 — часть пути"]
    assert find_prs(texts, REPOS) == (MUAI_141, SIM_293)
    assert MUAI_141.short == "muai#141"
    assert MUAI_141.url == "https://github.com/zapleoceo/muai/pull/141"


def test_known_repos_ignore_malformed_entries():
    assert known_repos("zapleoceo/muai, bad, a/b/c,") == {"muai": "zapleoceo/muai"}


def test_all_prs_merged_and_deployed_propose_close_with_evidence():
    v = decide(card(prs=((MUAI_141, DEPLOYED),)), NOW)
    assert (v.kind, v.close_as, v.reason) == (PROPOSE_CLOSE, "done", "muai#141 влит и выкачен")
    assert v.evidence["prs"][0]["deploy_run"].endswith("/runs/1")
    assert v.key == "prs:muai#141"


@pytest.mark.parametrize("other", [MERGED_ONLY, OPEN_PR, None])
def test_one_pr_not_deployed_or_unknown_blocks_the_proposal(other):
    assert decide(card(prs=((MUAI_141, DEPLOYED), (SIM_293, other))), NOW) is None


def test_fresh_activity_waits_before_proposing():
    assert decide(card(prs=((MUAI_141, DEPLOYED),), updated_at=NOW - timedelta(minutes=10)),
                  NOW) is None


def test_two_prs_reason_is_plural():
    v = decide(card(prs=((MUAI_141, DEPLOYED), (SIM_293, DEPLOYED))), NOW)
    assert v.reason == "muai#141, sim#293 влиты и выкачены"


@pytest.mark.parametrize("text", ["Дима отменил этот этап", "задача отменена владельцем",
                                  "снято владельцем 12.12", "cancelled by owner"])
def test_cancel_note_proposes_close_as_cancelled(text):
    v = decide(card(texts=(text,)), NOW)
    assert (v.kind, v.close_as) == (PROPOSE_CLOSE, "cancelled")
    assert "отмена" in v.reason


@pytest.mark.parametrize("text", ["миграция не отменена", "отмена не нужна", "отменяем?"])
def test_negated_or_question_is_not_a_cancel(text):
    assert decide(card(texts=(text,)), NOW) is None


def test_waiting_label_sets_waiting_with_its_owner():
    v = decide(card(status="in_progress", state="stale_progress", holder="claude",
                    lease_until=NOW + timedelta(hours=1),
                    texts=("sim#293: waiting_decision_owner=dima",)), NOW)
    assert (v.kind, v.decision_owner) == (SET_WAITING, "dima")


def test_waiting_text_defaults_to_owner_and_live_wait_is_respected():
    facts = card(texts=("ждёт решения владельца по выкату",))
    assert decide(facts, NOW).decision_owner == "owner"
    assert decide(replace(facts, waiting_until=NOW + timedelta(days=1)), NOW) is None


def test_holder_gone_returns_to_pool_but_not_after_late_progress():
    facts = card(status="in_progress", state="lease_expired", holder="codex",
                 lease_until=NOW - timedelta(hours=7))
    v = decide(facts, NOW)
    assert (v.kind, v.evidence["holder"]) == (RETURN_TO_POOL, "codex")
    assert "пропал" in v.reason
    assert decide(replace(facts, lease_until=NOW - timedelta(hours=2)), NOW) is None
    late = replace(facts, last_progress_at=NOW - timedelta(hours=1))
    assert decide(late, NOW) is None


def test_pr_evidence_wins_over_cancel_and_waiting():
    v = decide(card(prs=((MUAI_141, DEPLOYED),), texts=("ждёт решения Димы", "отменена")), NOW)
    assert (v.kind, v.close_as) == (PROPOSE_CLOSE, "done")


@pytest.mark.parametrize("over", [
    {"state": "needs_owner"}, {"state": "paused"}, {"state": "recovery_hold"},
    {"state": "handoff_pending"}, {"status": "done", "state": "done"}, {"attested": True}])
def test_owner_routes_and_finished_cards_are_left_alone(over):
    assert decide(card(prs=((MUAI_141, DEPLOYED),), **over), NOW) is None


def test_candidates():
    old = NOW - timedelta(hours=7)
    assert is_candidate("open", None, None, old, False, NOW)
    assert not is_candidate("open", None, None, NOW - timedelta(hours=1), False, NOW)
    assert is_candidate("open", None, None, NOW, True, NOW)
    assert is_candidate("in_progress", "c", NOW - timedelta(hours=7), NOW, False, NOW)
    assert not is_candidate("in_progress", "c", NOW + timedelta(hours=1), old, False, NOW)
    assert not is_candidate("done", None, None, old, True, NOW)
    assert has_marks(("отменена владельцем",)) and not has_marks(("в работе",))
