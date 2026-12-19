"""Отмены владельца, которые dot записал в Room, но задачи ещё открыты (часть R3).

Кусок бывшей страницы `/office/hourly`: список «ожидает записи в Room» и кнопка «Отменить все»
от имени владельца. Остальной часовой отчёт удалён; сам блок переедет в пульт карточкой
`office-redesign-r3-pending-cancellations`, после чего этот модуль и маршруты уйдут.

GET  /office/hourly/cancellations        — список (только владелец)
POST /office/hourly/apply-cancellations  — отменить все (владелец и same-origin)
"""
from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.room.owner_task_actions import cancel_by_owner
from vera_shared.room.tasks import TaskBusy, TaskNotFound

from dashboard.csrf import owner_post_gate
from dashboard.office_scope_record import SCOPE_PREFIX, _latest_scope_record
from dashboard.render import esc, owner_or_redirect
from dashboard.ui.shell import page

log = logging.getLogger(__name__)
router = APIRouter()
PAGE = "/office/hourly/cancellations"
_CLOSED = ("done", "cancelled")


async def load_pending() -> tuple[str | None, list[tuple[RoomTaskRow, str]]]:
    """→ (id записи Room со сверкой или None, [(задача, источник решения)]). Битая новейшая
    запись означает «охват неизвестен», а не молчаливый откат к старой."""
    async with get_session() as s:
        scope_rows = list((await s.execute(select(RoomMessageRow).where(
            RoomMessageRow.room == "main", RoomMessageRow.from_agent == "dot",
            RoomMessageRow.to_agent == "office-dashboard",
            RoomMessageRow.task_id.is_(None), RoomMessageRow.status == "info",
            RoomMessageRow.body.startswith(SCOPE_PREFIX),
        ).order_by(RoomMessageRow.id.desc()).limit(1))).scalars().all())
        record = _latest_scope_record(scope_rows)
        if record is None:
            return None, []
        pending = record[1][0]
        if not pending:
            return record[0].message_id, []
        rows = (await s.execute(select(RoomTaskRow).where(
            RoomTaskRow.room == "main",
            RoomTaskRow.task_id.in_([task_id for _, task_id in pending])))).scalars().all()
    return record[0].message_id, [(r, pending[(r.room, r.task_id)]) for r in rows
                                  if (r.room, r.task_id) in pending and r.status not in _CLOSED]


async def apply_pending_cancellations() -> dict[str, int]:
    _, pending = await load_pending()
    done = failed = 0
    for row, source in pending:
        try:
            result = await cancel_by_owner(room=row.room, task_id=row.task_id,
                                           reason=f"Отмена владельца по решению {source}")
            done += bool(result.get("changed"))
        except (TaskBusy, TaskNotFound, ValueError) as e:
            failed += 1
            log.warning("owner cancel %s/%s refused: %s", row.room, row.task_id, type(e).__name__)
    return {"cancelled": done, "failed": failed}


def pending_body(scope_id: str | None, pending: list[tuple[RoomTaskRow, str]]) -> str:
    head = "<h1>Отмены владельца, ожидающие записи в Room</h1>"
    if not scope_id:
        return head + ('<p class="muted">Сверка решений владельца об отмене не загружена; '
                       'полнота охвата неизвестна.</p>')
    if not pending:
        return head + (f'<p class="muted">Сверка по записи Room {esc(scope_id)}: '
                       'ожидающих записи отмен нет.</p>')
    items = "".join(
        f'<li><strong>{esc(row.title or row.task_id)}</strong> <span class="muted">'
        f'{esc(row.project or "Без проекта")} · запись Room: {esc(row.status)} · '
        f'источник {esc(source)} · '
        f'<a href="/office/hourly/detail/{quote(row.room, safe="")}/{quote(row.task_id, safe="")}">'
        f'{esc(row.task_id)}</a></span></li>'
        for row, source in sorted(pending, key=lambda pair: pair[0].task_id))
    return head + (
        f'<p class="muted">По записи Room {esc(scope_id)} вы решили их отменить, но в комнате они '
        'всё ещё открыты. Кнопка отменит их все от вашего имени; история задач сохранится.</p>'
        '<form method="post" action="/office/hourly/apply-cancellations" '
        "onsubmit=\"return confirm('Отменить все эти задачи?')\">"
        f'<button type="submit" class="danger">Отменить все {len(pending)}</button></form>'
        f'<ul>{items}</ul>')


@router.get(PAGE, response_class=HTMLResponse)
async def pending_page(request: Request) -> HTMLResponse:
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    scope_id, pending = await load_pending()
    return HTMLResponse(page("office", pending_body(scope_id, pending)),
                        headers={"Cache-Control": "private, no-store"})


@router.post("/office/hourly/apply-cancellations", response_model=None)
async def office_apply_cancellations(request: Request):
    if (denied := owner_post_gate(request)) is not None:
        return denied
    await apply_pending_cancellations()
    return RedirectResponse(PAGE, status_code=303)
