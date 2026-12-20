"""Ожидающие записи отмены из заметки решений владельца в Room, только чтение."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow

from dashboard.office_scope_record import SCOPE_PREFIX, _latest_scope_record
from dashboard.render import esc, owner_or_redirect
from dashboard.ui.shell import page

router = APIRouter()
PAGE = "/office/hourly/cancellations"
_CLOSED = ("done", "cancelled")


async def _pending_record(s: AsyncSession) -> tuple[str | None, dict[tuple[str, str], str]]:
    rows = list((await s.execute(select(RoomMessageRow).where(
        RoomMessageRow.room == "main", RoomMessageRow.from_agent == "dot",
        RoomMessageRow.to_agent == "office-dashboard",
        RoomMessageRow.task_id.is_(None), RoomMessageRow.status == "info",
        RoomMessageRow.body.startswith(SCOPE_PREFIX),
    ).order_by(RoomMessageRow.id.desc()).limit(1))).scalars().all())
    record = _latest_scope_record(rows)
    if record is None:
        return None, {}
    return record[0].message_id, record[1][0]


def _tasks(task_ids: list[str]) -> Select[tuple[RoomTaskRow]]:
    return select(RoomTaskRow).where(
        RoomTaskRow.room == "main", RoomTaskRow.task_id.in_(task_ids)
    ).order_by(RoomTaskRow.task_id)


async def load_pending() -> tuple[str | None, list[tuple[RoomTaskRow, str]]]:
    """Битая новейшая запись означает неизвестный охват, прежняя не используется."""
    async with get_session() as s:
        revision, pending = await _pending_record(s)
        if not pending:
            return revision, []
        rows = (await s.execute(_tasks([task_id for _, task_id in pending]))).scalars().all()
        return revision, [(row, pending[(row.room, row.task_id)]) for row in rows
                          if (row.room, row.task_id) in pending and row.status not in _CLOSED]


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
        f'<p class="muted">По записи Room {esc(scope_id)} эти карточки ещё открыты. '
        'Чтобы отменить конкретную задачу, откройте её в Пульте и выберите «Отменить задачу».</p>'
        f'<ul>{items}</ul>')


@router.get(PAGE, response_class=HTMLResponse)
async def pending_page(request: Request) -> HTMLResponse:
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    scope_id, pending = await load_pending()
    return HTMLResponse(page("office", pending_body(scope_id, pending)),
                        headers={"Cache-Control": "private, no-store"})
