"""Search the owner console's active and archived tasks using their visible text."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    ColumnElement,
    String,
    and_,
    case,
    cast,
    func,
    literal,
    or_,
    select,
    true,
    tuple_,
)
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office.full_brief import ACTION, HEAD, NEXT_ACTION_MAX, WRITER
from vera_shared.redact_view import MASK, redact_view

SearchKey = tuple[datetime, str, str]


def _full_brief() -> ColumnElement[str | None]:
    event, task = RoomTaskEventRow, RoomTaskRow
    length = NEXT_ACTION_MAX - len(HEAD) - 1
    abbreviated = literal(HEAD) + func.substr(event.text, 1, length) + literal("…")
    text = case((and_(func.length(event.text) > NEXT_ACTION_MAX, task.next_action == abbreviated),
                 event.text))
    return (select(text).where(
        event.room == task.room, event.task_id == task.task_id,
        event.kind == "metadata_updated", event.source_kind == "service", event.agent == WRITER,
        event.data["action"].as_string() == ACTION,
    ).correlate(task).order_by(event.id.desc()).limit(1).scalar_subquery())


def _ascii_candidate(field, term: str) -> ColumnElement[bool]:
    # Multibyte text must reach the Unicode matcher even under PostgreSQL's C collation.
    return or_(func.octet_length(field) > func.length(field), field.collate("C").icontains(term, autoescape=True))


def _matches_visible(terms: tuple[str, ...], *fields: str | None) -> bool:
    # A match would disclose redacted text even without returning an excerpt.
    shown = [redact_view(field).replace(MASK, " ").casefold() for field in fields if field]
    return all(any(term in field for field in shown) for term in terms)


async def search_page(s: AsyncSession, terms: tuple[str, ...], before: SearchKey | None,
                      size: int) -> tuple[int, list[SearchKey]]:
    task, note = RoomTaskRow, RoomTaskEventRow
    at, room, task_id = task.updated_at, task.room, task.task_id
    dialect = s.get_bind().dialect.name
    order_at = at
    if dialect == "sqlite":
        # SQLite's CURRENT_TIMESTAMP omits the fraction used by SQLAlchemy datetime binds.
        stamp_text = cast(at, String)
        order_at = case((func.length(stamp_text) == 19, stamp_text + ".000000"), else_=stamp_text)
    owner_notes = (select(func.aggregate_strings(note.text, "\n")).where(
        note.room == room, note.task_id == task_id, note.kind == "metadata_updated",
        note.agent == "owner", note.data["owner_note_id"].as_string().is_not(None),
    ).correlate(task).scalar_subquery())
    fields = (task.title, func.coalesce(_full_brief(), task.next_action), task.note, owner_notes)
    candidates = ()
    if dialect == "postgresql":
        candidates = tuple(or_(*(_ascii_candidate(field, term) for field in fields))
                           for term in terms if term.isascii())
    after = true()
    if before is not None:
        stamp, prior_room, prior_id = before
        prior_stamp = stamp.isoformat(sep=" ", timespec="microseconds") if dialect == "sqlite" else stamp
        after_tie = and_(order_at == prior_stamp, tuple_(room, task_id) > (prior_room, prior_id))
        after = or_(order_at < prior_stamp, after_tie)
    query = (select(at, room, task_id, after, *fields).where(*candidates)
             .order_by(order_at.desc(), room, task_id))
    total, page = 0, []
    folded = tuple(term.casefold() for term in terms)
    rows = await s.stream(query.execution_options(yield_per=100))
    try:
        async for stamp, task_room, key, on_page, *texts in rows:
            if not _matches_visible(folded, *texts):
                continue
            total += 1
            if on_page and len(page) <= size:
                page.append((stamp, task_room, key))
    finally:
        await rows.close()
    return total, page
