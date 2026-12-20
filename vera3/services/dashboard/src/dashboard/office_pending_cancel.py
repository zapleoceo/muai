"""Отмены владельца, которые dot записал в Room, но задачи ещё открыты (часть R3).

Кусок бывшей страницы `/office/hourly`: список «ожидает записи в Room» и кнопка «Отменить все»
от имени владельца. Остальной часовой отчёт удалён; сам блок переедет в пульт карточкой
`office-redesign-r3-pending-cancellations`, после чего этот модуль и маршруты уйдут.

GET  /office/hourly/cancellations        — список (только владелец)
POST /office/hourly/apply-cancellations  — отменить показанные (владелец и same-origin)

Контракт «снимок и ревизия» (его же берёт версия для пульта): страница кладёт в форму
`revision` (id записи Room с решениями) и `task_id` каждой показанной задачи. POST отменяет
только эти задачи и только если ревизия не сменилась и каждая показанная задача всё ещё в
списке той же записи; иначе 409 «список изменился, обновите» и ничего не отменяется. Заново пересчитанный список
владелец не видел, его отменять нельзя.
"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomMessageRow, RoomTaskRow
from vera_shared.room.owner_task_actions import cancel_locked_by_owner
from vera_shared.room.tasks import TaskBusy

from dashboard.csrf import owner_post_gate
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


class ListChanged(Exception):
    """Ревизия записи Room сменилась с момента, когда владелец смотрел список."""


async def apply_pending_cancellations(revision: str, shown: list[str]) -> dict[str, int]:
    """Отменить из показанного только то, что и сейчас значится в записи `revision`.

    `ListChanged`, если новейшая запись другая, её уже нет или показанная задача выпала из списка;
    задачи вне `shown` не трогаются."""
    wanted = set(shown)
    async with get_session() as s:
        rows = (await s.execute(_tasks(list(wanted)).with_for_update())).scalars().all()
        current, pending = await _pending_record(s)
        if current is None or current != revision or len(rows) != len(wanted):
            raise ListChanged(revision)
        if any(row.status in _CLOSED or (row.room, row.task_id) not in pending for row in rows):
            raise ListChanged(revision)
        for row in rows:
            source = pending[(row.room, row.task_id)]
            try:
                await cancel_locked_by_owner(s, row, reason=f"Отмена владельца по решению {source}")
            except TaskBusy as exc:
                raise ListChanged(revision) from exc
    return {"cancelled": len(rows), "failed": 0}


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
        'всё ещё открыты. Кнопка отменит именно этот список от вашего имени; если запись или '
        'список изменятся, страница попросит обновить её. История задач сохранится.</p>'
        '<form method="post" action="/office/hourly/apply-cancellations" '
        "onsubmit=\"return confirm('Отменить все эти задачи?')\">"
        f'<input type="hidden" name="revision" value="{esc(scope_id)}">'
        + "".join(f'<input type="hidden" name="task_id" value="{esc(row.task_id)}">'
                  for row, _ in pending)
        + f'<button type="submit" class="danger">Отменить все {len(pending)}</button></form>'
        f'<ul>{items}</ul>')


@router.get(PAGE, response_class=HTMLResponse)
async def pending_page(request: Request) -> HTMLResponse:
    if (resp := owner_or_redirect(request)) is not None:
        return resp
    scope_id, pending = await load_pending()
    return HTMLResponse(page("office", pending_body(scope_id, pending)),
                        headers={"Cache-Control": "private, no-store"})


@router.post("/office/hourly/apply-cancellations", response_model=None)
async def office_apply_cancellations(
        request: Request, revision: str = Form(..., max_length=128),  # noqa: B008
        task_id: list[str] = Form(..., max_length=200)):  # noqa: B008
    if (denied := owner_post_gate(request)) is not None:
        return denied
    try:
        await apply_pending_cancellations(revision, task_id)
    except ListChanged:
        return HTMLResponse(page("office", f'<h1>Список изменился</h1><p class="muted">Список '
                                 f'изменился, обновите: <a href="{PAGE}">открыть заново</a>. '
                                 'Ничего не отменено.</p>'),
                            status_code=409, headers={"Cache-Control": "private, no-store"})
    return RedirectResponse(PAGE, status_code=303)
