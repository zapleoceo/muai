"""Direct owner questions do not inherit business context from the model."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from brain_triage import triage_calls
from brain_triage.postprocess import postprocess_triage
from brain_triage.prompts import build_batch_prompt, build_single_prompt
from vera_shared.db.models import EventRow
from vera_shared.projects.rules import OWNER_TG_ID

DIRECT = {
    "role": "user", "private": True, "forwarded": False,
    "chat_id": OWNER_TG_ID, "sender_id": OWNER_TG_ID,
}


def _row(source: str = "vera_chat", role: str = "user") -> EventRow:
    return EventRow(
        id=71,
        source=source,
        account="chat:1",
        content_text="Какие задачи у PM?",
        metadata_={
            **DIRECT, "role": role,
            "reply_to_msg_id": 9,
            "unrelated": "not for the model",
        },
    )


@pytest.mark.parametrize(
    ("text", "guess", "expected"),
    [
        ("Сколько писем было за неделю", "veranda", "other"),
        ("Какие задачи у PM?", "itstep", "other"),
        ("Как дела?", "veranda", "other"),
        ("Какие задачи IT STEP?", "itstep", "itstep"),
        ("Veranda: поставки?", "veranda", "veranda"),
        ("IT STEP: финансы?", "other", "itstep"),
        ("IT STEP: задачи?", "veranda", "itstep"),
        ("Семья: здоровье?", "family", "family"),
    ],
)
def test_business_project_requires_text(text: str, guess: str, expected: str) -> None:
    result = postprocess_triage(
        {"project": guess, "topics": ["задачи", "финансы", "здоровье"]},
        "vera_chat",
        DIRECT,
        content=text,
    )
    assert result["project"] == expected
    assert result["topics"] == [
        t for t in ("задачи", "финансы", "здоровье") if t in text.lower()
    ]
    assert result["nature"] == "conversation_with_me"


@pytest.mark.parametrize(
    ("change", "text"),
    [
        ({"forwarded": True}, "Как дела?"),
        ({"forwarded": None}, "Как дела?"),
        ({"private": False}, "Как дела?"),
        ({"chat_id": -12}, "Как дела?"),
        ({"sender_id": 42, "chat_id": 42}, "Как дела?"),
        ({}, "Запиши итоги встречи"),
        ({}, "/help?"),
    ],
)
def test_outside_direct_questions_keeps_classification(change: dict, text: str) -> None:
    result = postprocess_triage(
        {"project": "itstep", "topics": ["финансы"]},
        "vera_chat", {**DIRECT, **change}, content=text,
    )
    assert result["project"] == "itstep" and result["topics"] == ["финансы"]


@pytest.mark.parametrize(
    ("source", "role"), [("gmail", "user"), ("voice", "user"), ("vera_chat", "vera")]
)
def test_other_sources_and_vera_answers_keep_their_classification(
    source: str, role: str,
) -> None:
    result = postprocess_triage(
        {"project": "itstep", "topics": ["финансы"]},
        source,
        {**DIRECT, "role": role},
        content="Как дела?",
    )
    assert result["project"] == "itstep" and result["topics"] == ["финансы"]


@pytest.mark.parametrize("batch", [False, True])
def test_source_context_is_allowlisted_data(batch: bool) -> None:
    row = _row()
    system, user = build_batch_prompt([row]) if batch else build_single_prompt(row)
    data = json.loads(user["content"].split("\n", 1)[1].rsplit("\n", 2)[0])
    event = data["events"][0] if batch else data
    assert event["source_context"] == {
        "role": "user",
        "private": True,
        "forwarded": False,
        "reply_to_msg_id": 9,
    }
    assert "source_context" in system["content"]
    assert row.content_text not in system["content"]
    assert "unrelated" not in user["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_real_call_neutralizes_model_guess(
    monkeypatch: pytest.MonkeyPatch, batch: bool,
) -> None:
    row = _row()
    answer = {
        "importance": 70,
        "project": "itstep",
        "topics": ["финансы", "задачи"],
        "needs_action": True,
        "signals": [{"type": "question", "summary": row.content_text}],
    }
    payload = {"results": [{"event_id": row.id, **answer}]} if batch else answer
    monkeypatch.setattr(
        triage_calls,
        "_request",
        AsyncMock(return_value=(json.dumps(payload), {}, set())),
    )
    monkeypatch.setattr(
        triage_calls, "load_owner_context", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        triage_calls, "resolve_triage_capability", AsyncMock(return_value="chat:fast")
    )
    result = (
        (await triage_calls.triage_group_batch([row]))[row.id]
        if batch
        else await triage_calls.triage_one(row)
    )
    assert result["project"] == "other" and result["topics"] == ["задачи"]
    assert result["needs_action"] is True and result["signals"] == answer["signals"]


def test_topic_substring_is_not_an_explicit_topic() -> None:
    result = postprocess_triage(
        {"project": "other", "topics": ["бар", "CRM", None, ""]},
        "vera_chat", DIRECT, content="Бардак в CRM?",
    )
    assert result["topics"] == ["CRM"]
