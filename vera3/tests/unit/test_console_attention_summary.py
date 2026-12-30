"""Сводка «что зависло»: правила подсчёта, реестр источников и совпадение с карточками доски."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from console_kit import client, console_app, seed_tasks
from dashboard.console import attention_summary as summary
from dashboard.console.attention_summary import Count, count_tasks, task_kind
from vera_shared.room.attention import Attention

pytestmark = pytest.mark.asyncio
URL = "/console/api/desktop/attention"


def item(state="in_progress", *, status="open", stage=None, **flags):
    """Карточка с нужным вниманием; поля, которых правила не читают, пустые."""
    row = SimpleNamespace(status=status, waiting_decision_owner=None, waiting_until=None, waiting_reason=None)
    voice = flags.pop("voice_delivery", None)
    att = Attention(state, "", None, None, None, board_stage=stage, **flags)
    return SimpleNamespace(row=row, attention=att, voice_delivery=voice)


def test_question_to_the_owner_is_a_question():
    assert task_kind(item("needs_owner", stage="me")) == "questions"


def test_question_wins_over_blockage_and_is_counted_once():
    both = item("needs_owner", stage="stuck", question_blocked=True)
    assert task_kind(both) == "questions"
    assert count_tasks([both]) == Count(questions=1, blocked=0)


@pytest.mark.parametrize("stage", ["stuck"])
def test_standing_work_is_blocked(stage):
    assert task_kind(item("blocked", stage=stage)) == "blocked"


def test_work_question_in_jira_is_blocked_not_a_question():
    # Рабочий вопрос в Jira владелец не получает: работа стоит.
    jira = item("waiting", stage="stuck", question_with="Jira", question_blocked=True)
    assert task_kind(jira) == "blocked"


@pytest.mark.parametrize("stage", ["waiting", "check", "release", "work", "new", "paused", "me"])
def test_normal_waiting_and_pause_are_not_blockages(stage):
    # Срок, CI, проверка, выпуск и пауза владельца — штатное, не блокировка.
    assert task_kind(item("waiting", stage=stage)) is None


def test_owner_pause_is_never_counted_even_if_it_stands():
    assert task_kind(item("blocked", stage="stuck", owner_paused=True)) is None
    assert task_kind(item("paused")) is None


@pytest.mark.parametrize("state", ["done", "cancelled"])
def test_closed_cards_are_not_counted(state):
    assert task_kind(item(state, status=state, stage="stuck")) is None


def test_voice_delivery_check_is_not_counted():
    assert task_kind(item("blocked", stage="stuck", voice_delivery="check")) is None


@pytest.mark.parametrize("state", ["blocked", "stale_progress", "lease_expired", "recovery_hold"])
def test_without_board_stage_standing_states_are_blocked(state):
    assert task_kind(item(state)) == "blocked"


def test_without_board_stage_progress_is_not_blocked():
    assert task_kind(item("in_progress")) is None


def test_count_tasks_sums_each_kind():
    cards = [item("needs_owner", stage="me"), item("needs_owner", stage="me"), item("blocked", stage="stuck"),
             item("in_progress", stage="work"), item("done", status="done")]
    assert count_tasks(cards) == Count(questions=2, blocked=1)


async def test_new_source_is_added_by_registration_and_a_failed_one_is_not_zero(sqlite_db, monkeypatch):
    registered = []
    monkeypatch.setattr(summary, "_SOURCES", registered)

    @summary.source("alpha", "alpha-nested")
    async def alpha():
        return {"alpha": Count(questions=2), "alpha-nested": Count(blocked=1)}

    @summary.source("beta")
    async def beta():
        raise RuntimeError("source is down")

    result = await summary.attention_summary()
    assert result.sections == {"alpha": Count(questions=2), "alpha-nested": Count(blocked=1)}
    assert result.unavailable == ["beta"]


async def test_finance_numbers_unknown_make_the_section_unavailable(sqlite_db, monkeypatch):
    async def counts(month=""):
        return {"review": 3, "questions": None, "proposals": None, "more": False}

    monkeypatch.setattr(summary.review_queue, "counts", counts)
    monkeypatch.setattr(summary, "_SOURCES", [(("finance",), summary._finance)])
    result = await summary.attention_summary()
    assert result.sections == {} and result.unavailable == ["finance"]


async def test_finance_sums_review_questions_and_proposals(sqlite_db, monkeypatch):
    async def counts(month=""):
        return {"review": 3, "questions": 2, "proposals": 1, "more": False}

    monkeypatch.setattr(summary.review_queue, "counts", counts)
    monkeypatch.setattr(summary, "_SOURCES", [(("finance",), summary._finance)])
    assert (await summary.attention_summary()).sections == {"finance": Count(questions=6)}


async def test_endpoint_tasks_match_the_board_cards(sqlite_db):
    await seed_tasks()
    async with client(console_app()) as api:
        response = await api.get(URL)
        board = (await api.get("/console/api/queue/board")).json()
    assert response.status_code == 200
    body = response.json()
    asked = sum(1 for card in board["items"] if card["asks_owner"] and card["state"] != "done")
    assert body["sections"]["tasks"]["questions"] == asked
    assert set(body) == {"sections", "unavailable"}
    assert all(set(part) == {"questions", "blocked"} for part in body["sections"].values())
    # Каждый обязательный источник отвечает числом, а не пропуском.
    assert {"tasks", "inbox", "prompt-proposals", "approvals", "vera-approvals"} <= body["sections"].keys() | set(
        body["unavailable"])
