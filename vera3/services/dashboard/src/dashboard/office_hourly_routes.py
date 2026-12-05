"""Owner-only live hourly report within the Vera dashboard."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from vera_shared.room.owner_task_actions import cancel_by_owner
from vera_shared.room.tasks import TaskBusy, TaskNotFound

from dashboard.csrf import owner_gate, owner_post_gate
from dashboard.office_card_details import safe_text
from dashboard.office_hourly_service import (
    HourlyCard,
    load_recent_task_events,
    load_report,
)
from dashboard.office_hourly_view import modal_body, report_body
from dashboard.office_owner_cancel import apply_pending_cancellations
from dashboard.office_voice_delivery import CHECK, SENDING, VOICE_STATUS_TEXT
from dashboard.render import _render, owner_or_blank_401, owner_or_redirect
from dashboard.tasks_service import load_detail

router = APIRouter()


@router.get("/office/hourly", response_class=HTMLResponse)
async def office_hourly(request: Request, show_closed: bool = False) -> HTMLResponse:
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    return HTMLResponse(_render("office", report_body(
        await load_report(include_closed=show_closed), show_closed=show_closed), wide=True),
                        headers={"Cache-Control": "private, no-store"})


@router.get("/office/hourly/detail/{room}/{task_id}", response_class=HTMLResponse)
async def office_hourly_detail(request: Request, room: str, task_id: str) -> HTMLResponse:
    if (resp := owner_or_blank_401(request)) is not None:
        return resp
    found = await load_detail(room, task_id)
    if found is None:
        return HTMLResponse("Задача не найдена", status_code=404)
    item, _, questions = found
    events = await load_recent_task_events(room, task_id)
    return HTMLResponse(modal_body(item, events, questions),
                        headers={"Cache-Control": "private, no-store"})


@router.post("/office/hourly/apply-cancellations", response_model=None)
async def office_apply_cancellations(request: Request):
    if (denied := owner_post_gate(request)) is not None:
        return denied
    await apply_pending_cancellations()
    return RedirectResponse("/office/hourly", status_code=303)


@router.get("/office/hourly/mobile", response_model=None)
async def office_mobile(request: Request) -> Response:
    """Minimal native-widget projection; same owner gate and Office scope."""
    if (denied := owner_gate(request)) is not None:
        denied.headers["Cache-Control"] = "private, no-store"
        return denied
    report = await load_report(include_closed=False)
    tasks = []
    for card in report.cards:
        question = card.question
        tasks.append({
            "room": card.row.room,
            "id": card.row.task_id,
            "title": safe_text(card.row.title or card.row.task_id, 300),
            "status": card.status,
            "next_action": safe_text(VOICE_STATUS_TEXT.get(getattr(card, "voice_delivery", None),
                                                     card.row.next_action), 2000),
            "question": {
                "id": question.qid,
                "text": safe_text(question.question, 16000),
            } if question is not None and question.status == "open" else None,
        })
    tasks.sort(key=lambda task: task["question"] is None)
    return JSONResponse(
        {"schema": 1, "as_of": report.as_of.isoformat(), "tasks": tasks},
        headers={"Cache-Control": "private, no-store", "Vary": "Cookie"},
    )


# Keep raw event data, session/account identifiers, and questions out of this projection.
_MOBILE_HISTORY_KINDS = frozenset({
    "progress", "done", "blocked", "unblocked", "paused", "resumed",
    "waiting", "handoff_accept", "metadata_updated", "cancelled",
})
_UTC_OFFSET = "+00:00"
_MOBILE_HEADERS = {"Cache-Control": "private, no-store", "Vary": "Cookie"}


def _mobile_error(code: int, error: str) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=code, headers=_MOBILE_HEADERS)


async def _mobile_scoped_card(room: str, task_id: str) -> HourlyCard | None:
    report = await load_report(include_closed=False)
    return next((c for c in report.cards if (c.row.room, c.row.task_id) == (room, task_id)), None)


def _mobile_guard(response: JSONResponse) -> JSONResponse:
    response.headers.update(_MOBILE_HEADERS)
    return response


@router.get("/office/hourly/mobile/{room}/{task_id}", response_model=None)
async def office_mobile_detail(request: Request, room: str, task_id: str) -> Response:
    if (denied := owner_gate(request)) is not None:
        return _mobile_guard(denied)
    card = await _mobile_scoped_card(room, task_id)
    if card is None:
        return _mobile_error(404, "task_not_found")
    events = await load_recent_task_events(room, task_id)
    executor = card.details.executor if card.details else None
    return JSONResponse({
        "schema": 1,
        "updated_at": card.row.updated_at.isoformat(),
        "responsible": safe_text(card.row.responsible, 128) or None,
        "executor": {"name": safe_text(executor.name, 128), "label": executor.label} if executor else None,
        "events": [{
            "at": event.at.isoformat() + ("" if event.at.tzinfo else _UTC_OFFSET),
            "kind": event.kind,
            "text": safe_text(event.text, 1000),
        } for event in events if event.kind in _MOBILE_HISTORY_KINDS
           and (event.kind != "done" or getattr(card, "voice_delivery", None) not in (SENDING, CHECK))][:30],
    }, headers=_MOBILE_HEADERS)


@router.post("/office/hourly/mobile/{room}/{task_id}/cancel", response_model=None)
async def office_mobile_cancel(request: Request, room: str, task_id: str,
                               updated_at: str = Form(""), reason: str = Form(""),  # noqa: B008
                               confirm: str = Form("")) -> Response:  # noqa: B008
    if (denied := owner_post_gate(request)) is not None:
        return _mobile_guard(denied)
    if confirm != "cancel" or not (1 <= len(reason.strip()) <= 2000) or not (1 <= len(updated_at) <= 40):
        return _mobile_error(422, "confirmation_and_reason_required")
    card = await _mobile_scoped_card(room, task_id)
    if card is None:
        return _mobile_error(404, "task_not_found")
    if getattr(card, "voice_delivery", None) in (SENDING, CHECK):
        return _mobile_error(409, "refresh_or_contact_coordinator")
    try:
        result = await cancel_by_owner(room=room, task_id=task_id, reason=reason,
                                       expected_updated_at=updated_at, via="office_android")
    except TaskNotFound:
        return _mobile_error(404, "task_not_found")
    except TaskBusy:
        return _mobile_error(409, "refresh_or_contact_coordinator")
    except ValueError:
        return _mobile_error(422, "confirmation_and_reason_required")
    return JSONResponse({"schema": 1, "status": "cancelled", "changed": bool(result["changed"])},
                        headers=_MOBILE_HEADERS)
