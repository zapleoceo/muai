"""Owner-only mobile projection, no writes and no independent task selection."""
from __future__ import annotations

import base64
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from dashboard.office_hourly_routes import (
    office_mobile,
    office_mobile_cancel,
    office_mobile_detail,
)


def finish(coroutine: Any) -> Any:
    try:
        coroutine.send(None)
    except StopIteration as complete:
        return complete.value
    raise AssertionError("unexpected I/O")


def request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/office/hourly/mobile",
                    "headers": []})


def test_mobile_denies_before_reading() -> None:
    denied = JSONResponse({"error": "unauthorized"}, status_code=401)
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=denied), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock()
    ) as load:
        response = finish(office_mobile(request()))
    assert response.status_code == 401
    assert response.headers["cache-control"] == "private, no-store"
    load.assert_not_awaited()


def card(task_id: str, question: Any = None) -> SimpleNamespace:
    return SimpleNamespace(row=SimpleNamespace(
        room="main", task_id=task_id, title="Task " + task_id, next_action="Next"),
        status="in progress", question=question)


def test_mobile_uses_existing_scope_and_prioritizes_questions() -> None:
    question = SimpleNamespace(qid=7, question="Proceed?", status="open")
    report = SimpleNamespace(as_of=datetime(2026, 11, 14),
                             cards=[card("A"), card("B", question)])
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock(return_value=report)
    ) as load:
        response = finish(office_mobile(request()))
    load.assert_awaited_once_with(include_closed=False)
    result = json.loads(response.body)
    assert result["schema"] == 1
    assert [task["id"] for task in result["tasks"]] == ["B", "A"]
    assert result["tasks"][0]["question"] == {"id": 7, "text": "Proceed?"}
    assert result["tasks"][1]["question"] is None
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["vary"] == "Cookie"


def test_mobile_applies_redaction_to_all_human_text() -> None:
    report = SimpleNamespace(as_of=datetime(2026, 11, 14),
                             cards=[card("A", SimpleNamespace(qid=1, question="secret", status="open"))])
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock(return_value=report)
    ), patch("dashboard.office_hourly_routes.safe_text", return_value="[redacted]") as redact:
        result = json.loads(finish(office_mobile(request())).body)
    assert redact.call_count == 3
    assert result["tasks"][0]["title"] == "[redacted]"
    assert result["tasks"][0]["next_action"] == "[redacted]"
    assert result["tasks"][0]["question"]["text"] == "[redacted]"


def test_mobile_never_returns_answered_question_as_actionable() -> None:
    report = SimpleNamespace(as_of=datetime(2026, 11, 14),
                             cards=[card("A", SimpleNamespace(qid=1, question="old", status="answered"))])
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock(return_value=report)
    ):
        result = json.loads(finish(office_mobile(request())).body)
    assert result["tasks"][0]["question"] is None

def test_mobile_answer_guard_is_atomic_and_rejects_answered_question() -> None:
    import pytest
    from vera_shared.room import questions

    session = SimpleNamespace(get=AsyncMock())
    question = SimpleNamespace(status="answered")
    with (
        patch.object(questions, "_question", AsyncMock(return_value=question)),
        pytest.raises(questions.QuestionState, match="no longer open"),
    ):
        finish(questions._answer_in(
            session, "main", "T", 1, "Different answer", "owner", require_open=True))
    session.get.assert_not_awaited()


def test_mobile_answer_forwards_opt_in_guard() -> None:
    from vera_shared.room import questions

    session = SimpleNamespace()
    with patch.object(questions, "_answer_in", AsyncMock(return_value=({}, True))) as inner:
        finish(questions.answer(room="main", task_id="T", qid=1, text=" Yes ",
                                s=session, require_open=True))
    inner.assert_awaited_once_with(session, "main", "T", 1, "Yes", "owner", require_open=True)


def detail_card(room: str = "main", task_id: str = "T") -> SimpleNamespace:
    return SimpleNamespace(
        row=SimpleNamespace(room=room, task_id=task_id,
                            responsible="dot", updated_at=datetime(2026, 12, 4)),
        details=SimpleNamespace(executor=SimpleNamespace(name="claude", label="active lease")),
    )


def test_mobile_detail_requires_owner() -> None:
    denied = JSONResponse({"error": "unauthorized"}, status_code=401)
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=denied), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock()
    ) as load:
        response = finish(office_mobile_detail(request(), "main", "T"))
    assert response.status_code == 401
    assert response.headers["vary"] == "Cookie"
    load.assert_not_awaited()


def test_mobile_detail_requires_exact_scope_and_room() -> None:
    report = SimpleNamespace(cards=[detail_card(room="another-room")])
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock(return_value=report)
    ), patch("dashboard.office_hourly_routes.load_recent_task_events", AsyncMock()) as history:
        response = finish(office_mobile_detail(request(), "main", "T"))
    assert response.status_code == 404
    history.assert_not_awaited()


def test_mobile_history_bounds_and_redacts_allowlisted_entries() -> None:
    report = SimpleNamespace(cards=[detail_card()])
    event = SimpleNamespace(kind="progress", at=datetime(2026, 12, 4), text="result",
                            data={"receipt": "not exposed"}, account="not exposed")
    hidden = SimpleNamespace(kind="ask", at=event.at, text="not exposed")
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock(return_value=report)
    ), patch("dashboard.office_hourly_routes.load_recent_task_events",
             AsyncMock(return_value=[hidden, *[event] * 31])) as history, patch(
        "dashboard.office_hourly_routes.safe_text", return_value="[redacted]"
    ):
        response = finish(office_mobile_detail(request(), "main", "T"))
    history.assert_awaited_once_with("main", "T")
    result = json.loads(response.body)
    assert result["responsible"] == "[redacted]"
    assert result["executor"] == {"name": "[redacted]", "label": "active lease"}
    assert result["updated_at"] == "2026-12-04T00:00:00"
    assert result["events"] == [{
        "at": "2026-12-04T00:00:00+00:00", "kind": "progress", "text": "[redacted]",
    }] * 30
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("status", [401, 403])
def test_mobile_cancel_denies_before_scope_or_write(status: int) -> None:
    denied = JSONResponse({"error": "denied"}, status_code=status)
    with patch("dashboard.office_hourly_routes.owner_post_gate", return_value=denied), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock()
    ) as load, patch("dashboard.office_hourly_routes.cancel_by_owner", AsyncMock()) as cancel:
        response = finish(office_mobile_cancel(request(), "main", "T", "latest", "reason", "cancel"))
    assert response.status_code == status
    load.assert_not_awaited()
    cancel.assert_not_awaited()


@pytest.mark.parametrize("version,reason,confirmation", [
    ("", "reason", "cancel"), ("v", " ", "cancel"), ("v", "reason", ""), ("v", "x" * 2001, "cancel"),
])
def test_mobile_cancel_requires_confirmed_reason_and_version(
    version: str, reason: str, confirmation: str,
) -> None:
    with patch("dashboard.office_hourly_routes.owner_post_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock()
    ) as load:
        response = finish(office_mobile_cancel(request(), "main", "T", version, reason, confirmation))
    assert response.status_code == 422
    load.assert_not_awaited()


@pytest.mark.parametrize("visible,status", [(False, 404), (True, 200)])
def test_mobile_cancel_delegates_only_scoped_explicit_action(visible: bool, status: int) -> None:
    from dashboard import office_hourly_routes as routes

    report = SimpleNamespace(cards=[detail_card()] if visible else [])
    with patch.object(routes, "owner_post_gate", return_value=None), patch.object(
        routes, "load_report", AsyncMock(return_value=report)
    ), patch.object(routes, "cancel_by_owner", AsyncMock(return_value={"changed": True})) as cancel:
        response = finish(office_mobile_cancel(request(), "main", "T", "version", "because", "cancel"))
    assert response.status_code == status
    if visible:
        cancel.assert_awaited_once_with(room="main", task_id="T", reason="because",
                                        expected_updated_at="version", via="office_android")
        assert json.loads(response.body) == {"schema": 1, "status": "cancelled", "changed": True}
    else:
        cancel.assert_not_awaited()


def test_mobile_cancel_does_not_expose_business_rule_exception() -> None:
    from dashboard import office_hourly_routes as routes

    report = SimpleNamespace(cards=[detail_card()])
    with patch.object(routes, "owner_post_gate", return_value=None), patch.object(
        routes, "load_report", AsyncMock(return_value=report)
    ), patch.object(routes, "cancel_by_owner", AsyncMock(side_effect=routes.TaskBusy("internal reason"))):
        response = finish(office_mobile_cancel(request(), "main", "T", "version", "because", "cancel"))
    assert response.status_code == 409
    assert b"internal" not in response.body


def test_owner_cancel_checks_version_after_row_lock_and_before_writes() -> None:
    from vera_shared.room import owner_task_actions as actions

    row = SimpleNamespace(updated_at=datetime(2026, 12, 4), status="open")
    session = SimpleNamespace()

    @asynccontextmanager
    async def get_session() -> Any:
        yield session

    with patch.object(actions, "get_session", get_session), patch.object(
        actions, "_locked", AsyncMock(return_value=row)
    ) as lock, patch.object(actions, "apply_cancel", AsyncMock()) as cancel, pytest.raises(
        actions.TaskBusy, match="task changed since confirmation"
    ):
        finish(actions.cancel_by_owner(room="main", task_id="T", reason="because",
                                       expected_updated_at="older"))
    lock.assert_awaited_once_with(session, "main", "T")
    cancel.assert_not_awaited()


def test_mobile_pending_voice_shows_delivery_without_raw_done_event_or_cancel():
    from dashboard.office_voice_delivery import SENDING, VOICE_STATUS_TEXT

    item = detail_card()
    item.row.title, item.row.next_action = "Voice", "Old action"
    item.voice_delivery, item.status, item.question = SENDING, "В работе", None
    report = SimpleNamespace(as_of=datetime(2030, 1, 1), cards=[item])
    done = SimpleNamespace(kind="done", at=report.as_of, text="not delivered")
    with patch("dashboard.office_hourly_routes.owner_gate", return_value=None), patch(
        "dashboard.office_hourly_routes.load_report", AsyncMock(return_value=report)
    ), patch("dashboard.office_hourly_routes.load_recent_task_events",
             AsyncMock(return_value=[done])), patch(
        "dashboard.office_hourly_routes.owner_post_gate", return_value=None
    ), patch("dashboard.office_hourly_routes.cancel_by_owner", AsyncMock()) as cancel:
        listing = json.loads(finish(office_mobile(request())).body)
        detail = json.loads(finish(office_mobile_detail(request(), "main", "T")).body)
        response = finish(office_mobile_cancel(request(), "main", "T",
                                              updated_at="2030-01-01T00:00:00",
                                              reason="stop", confirm="cancel"))
    assert listing["tasks"][0]["next_action"] == VOICE_STATUS_TEXT[SENDING]
    assert listing["tasks"][0]["status"] == "В работе"
    assert detail["events"] == []
    assert response.status_code == 409
    cancel.assert_not_awaited()
