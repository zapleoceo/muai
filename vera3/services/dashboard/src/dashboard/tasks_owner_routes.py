"""Действия владельца над задачей, которые вызывает страница `/office/hourly`, и ручное
восстановление (`recover`, `start`).

Все POST — за `owner_post_gate` (сессия владельца + same-origin). Коды: 404 нет задачи,
409 состояние (живая аренда, устаревший fencing, финальная задача), 422 неверные поля
(в т.ч. `unresolved_question`). Ответы, ожидания и вопросы закрывает пульт (`console/actions.py`).
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import APIRouter, Form, Path, Request
from fastapi.responses import HTMLResponse
from vera_shared.room.tasks import StaleLease, TaskBusy, TaskNotFound

from dashboard.csrf import owner_post_gate
from dashboard.render import esc
from dashboard.tasks_service import (
    owner_close_broker_run,
    owner_move,
    owner_pause,
    owner_recover,
    owner_start,
)

router = APIRouter()


def _problem(msg: str, code: int) -> HTMLResponse:
    return HTMLResponse(f'<p class="muted">{esc(msg)}</p>', status_code=code)


async def _guarded(request: Request,
                   call: Callable[[], Awaitable[Any]]) -> HTMLResponse:
    """Действие вызывается только после ворот владельца."""
    if (denied := owner_post_gate(request)) is not None:
        return denied
    try:
        await call()
    except TaskNotFound as e:
        return _problem(str(e), 404)
    except (TaskBusy, StaleLease) as e:
        return _problem(str(e), 409)
    except ValueError as e:
        return _problem(str(e), 422)
    return HTMLResponse('<p>Готово</p>')


@router.post("/tasks/{room}/{task_id}/pause", response_class=HTMLResponse)
async def task_pause(request: Request, room: str, task_id: str,
                     reason: str = Form(...)):  # noqa: B008
    return await _guarded(request, lambda: owner_pause(room, task_id, reason, paused=True))


@router.post("/tasks/{room}/{task_id}/resume", response_class=HTMLResponse)
async def task_resume(request: Request, room: str, task_id: str,
                      reason: str = Form(...)):  # noqa: B008
    return await _guarded(request, lambda: owner_pause(room, task_id, reason, paused=False))


@router.post("/tasks/{room}/{task_id}/broker-run/close", response_class=HTMLResponse)
async def task_broker_run_close(request: Request, room: str, task_id: str,
                                reason: str = Form(...),  # noqa: B008
                                expected_fencing_token: int = Form(..., ge=0, le=2**62),  # noqa: B008
                                run_ended: bool = Form(False)):  # noqa: B008
    return await _guarded(request, lambda: owner_close_broker_run(
        room, task_id, reason, expected_fencing_token, run_ended=run_ended))


@router.post("/tasks/{room}/{task_id}/recover", response_class=HTMLResponse)
async def task_recover(request: Request, room: str, task_id: str,
                       expected_fencing_token: int = Form(..., ge=0, le=2**62),  # noqa: B008
                       stop_source: str = Form(...),  # noqa: B008
                       effects: str = Form(...),  # noqa: B008
                       residual_risk_ack: bool = Form(False),  # noqa: B008
                       run_ref: str | None = Form(None),  # noqa: B008
                       stop_ref: str | None = Form(None)):  # noqa: B008
    return await _guarded(request, lambda: owner_recover(
        room, task_id, expected_fencing_token, stop_source=stop_source, effects=effects,
        residual_risk_ack=residual_risk_ack, run_ref=run_ref, stop_ref=stop_ref))


@router.post("/tasks/{room}/{task_id}/start", response_class=HTMLResponse)
async def task_start(request: Request, room: str, task_id: str,
                     expected_fencing_token: int = Form(..., ge=0, le=2**62),  # noqa: B008
                     status: str = Form("keep"),  # noqa: B008
                     clear_wait: bool = Form(False),  # noqa: B008
                     auto_pickup: str = Form("keep"),  # noqa: B008
                     reason: str | None = Form(None)):  # noqa: B008
    return await _guarded(request, lambda: owner_start(
        room, task_id, expected_fencing_token, status=status, clear_wait=clear_wait,
        auto_pickup=auto_pickup, reason=reason))


@router.post("/tasks/{room}/{task_id}/move/{action}", response_class=HTMLResponse)
async def task_move(request: Request, room: str, task_id: str,
                    action: str = Path(..., pattern="^(continue|snooze|cancel)$"),  # noqa: B008
                    reason: str = Form(...)):  # noqa: B008
    return await _guarded(request,
                          lambda: owner_move(room, task_id, reason, action=action))
