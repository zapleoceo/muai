"""Разделы и записи Wiki в базе. Правила — `notes`; транзакцию открывает и закрывает вызывающий.

Право проверяется при каждом обращении, а не при создании: роль читателя, источник каждой записи (включён ли,
не отозван, не скрыт ли событие) и карточка человека у личного раздела. Закрытое не показывается и не ищется,
а только считается. Текст записей в журнал не попадает.
"""
from __future__ import annotations

import secrets
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.knowledge.accounts import load_accounts
from vera_shared.knowledge.entity_keys import entity_key, entity_of, is_topic_key
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.intake_repo import load_views
from vera_shared.knowledge.notes import (
    MAX_PAGE,
    Actor,
    Conflict,
    Duplicate,
    Kind,
    NoteError,
    NoteView,
    NotFound,
    SectionView,
    Source,
    SourceIn,
    Stale,
    clean_body,
    clean_kind,
    clean_reason,
    clean_source,
    clean_title,
    dedupe_key,
    norm_title,
    require,
    require_confirmed,
)
from vera_shared.knowledge.origins import readable_rows
from vera_shared.knowledge.queue import digest
from vera_shared.knowledge.scope import Reader
from vera_shared.knowledge.wiki import topic_names
from vera_shared.links.context_data import owner_entity_id
from vera_shared.timeutil import utc_naive_now

_SECTION = "SELECT id, topic_key, title, personal, entity_id, created_at FROM wiki_sections"
_LATEST = (
    "SELECT n.note_id, n.section_id, n.kind, n.version, n.status, n.updated_at, v.body, v.source_kind,"
    " v.source_event_id, v.source_label, v.source_event_fingerprint FROM wiki_notes n JOIN wiki_note_versions v"
    " ON v.note_id = n.note_id AND v.version = n.version")


async def _journal(s: AsyncSession, actor: Actor, action: str, section: int, note: str | None = None,
                   version: int | None = None) -> None:
    await s.execute(text(
        "INSERT INTO wiki_journal (at, actor, action, section_id, note_id, version)"
        " VALUES (:at, :actor, :action, :section, :note, :version)"),
        {"at": utc_naive_now(), "actor": actor.name, "action": action, "section": section, "note": note,
         "version": version})


async def _owner_person(s: AsyncSession) -> int | None:
    entity = await owner_entity_id(s)
    if entity is None:
        return None
    row = (await s.execute(text("SELECT type FROM entities WHERE id = :id"), {"id": entity})).first()
    return entity if row is not None and row[0] == "person" else None


def _belongs_to_owner(row: Any, owner: int | None) -> bool:
    return owner is not None and row[4] == owner and row[1] == entity_key(owner)


async def _section_row(s: AsyncSession, section_id: int) -> Any:
    return (await s.execute(text(_SECTION + " WHERE id = :id"), {"id": section_id})).first()


async def _open_section(s: AsyncSession, actor: Actor, section_id: int) -> Any:
    """Раздел, который этот читатель вправе видеть. Нет такого и закрыт — один и тот же ответ."""
    require(actor)
    row = await _section_row(s, section_id)
    if row is None or (row[3] and not _belongs_to_owner(row, await _owner_person(s))):
        raise NotFound("no such section")
    return row


async def _event_sources(s: AsyncSession, reader: Reader, ids: Iterable[int]) -> dict[int, EventView]:
    """События, которые читатель вправе видеть сейчас. Скрытого, изменённого источника и закрытого ящика в ответе нет."""
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    accounts = await load_accounts(s)
    readable = await readable_rows(s, wanted, reader, accounts)
    views = await load_views(s, readable, accounts.is_open) if readable else []
    return {view.row_id: view for view in views if isinstance(view, EventView)}


def _fingerprint(view: EventView) -> str:
    ref = view.ref
    return digest(*ref.event, ref.revision, view.scope)


def _origin(view: EventView | None, fingerprint: str | None) -> dict[str, Any] | None:
    if view is None or fingerprint is None or _fingerprint(view) != fingerprint:
        return None
    return {"kind": Source.EVENT.value, "event_id": view.row_id, "source": view.source,
            "occurred_at": view.occurred_at}


def _note(row: Any, sources: dict[int, EventView]) -> NoteView | None:
    if row[7] == Source.EVENT.value:
        origin = _origin(sources.get(row[8]), row[10])
        if origin is None:
            return None
    else:
        origin = {"kind": Source.OWNER_STATEMENT.value, "label": row[9]}
    return NoteView(row[0], Kind(row[2]), row[3], row[4], row[6], origin, _when(row[5]))


def _when(value: Any) -> datetime:
    return datetime.fromisoformat(value) if isinstance(value, str) else value


async def _views(s: AsyncSession, actor: Actor, sections: Sequence[Any], *, live_only: bool = True,
                 words: Sequence[str] = ()) -> list[SectionView]:
    """Разделы с записями, источники которых сейчас доступны читателю."""
    if not sections:
        return []
    query = text(_LATEST + " WHERE n.section_id IN :ids" + (" AND n.status = 'active'" if live_only else "")
                 + " ORDER BY n.updated_at DESC, n.note_id").bindparams(bindparam("ids", expanding=True))
    rows = (await s.execute(query, {"ids": [row[0] for row in sections]})).all()
    sources = await _event_sources(
        s, actor.reader, (r[8] for r in rows if r[7] == Source.EVENT.value and r[10] is not None))
    found: dict[int, list[NoteView]] = {}
    closed: dict[int, int] = {}
    for row in rows:
        view = _note(row, sources)
        if view is None:
            closed[row[1]] = closed.get(row[1], 0) + 1
        elif not words or all(w in f"{view.text} {view.source.get('label') or ''}".casefold() for w in words):
            found.setdefault(row[1], []).append(view)
    return [SectionView(row[0], row[1], row[2], bool(row[3]), _when(row[5]), tuple(found.get(row[0], ())),
                        closed.get(row[0], 0)) for row in sections]


async def _readable(s: AsyncSession, actor: Actor, where: str = "", params: dict[str, Any] | None = None) -> list[Any]:
    """Личные разделы читаются только на действующей карточке владельца."""
    require(actor)
    rows = (await s.execute(text(_SECTION + where + " ORDER BY created_at, id"), params or {})).all()
    owner = await _owner_person(s) if any(row[3] for row in rows) else None
    return [row for row in rows if not row[3] or _belongs_to_owner(row, owner)]


async def sections_of(s: AsyncSession, actor: Actor, topic_key: str) -> list[SectionView]:
    """Разделы одной темы с действующими записями."""
    if not is_topic_key(topic_key):
        raise NoteError("not a topic key")
    return await _views(s, actor, await _readable(s, actor, " WHERE topic_key = :key", {"key": topic_key}))


async def section_topics(s: AsyncSession, actor: Actor) -> dict[str, int]:
    """Темы, у которых есть доступные разделы, и сколько их."""
    counts: dict[str, int] = {}
    for row in await _readable(s, actor):
        counts[row[1]] = counts.get(row[1], 0) + 1
    return counts


async def create_section(s: AsyncSession, actor: Actor, topic_key: str, title: str, *, personal: bool | None,
                         confirmed: bool) -> tuple[SectionView, bool]:
    """Раздел темы. `personal` называется явно, до записей, и позже не меняется. → (раздел, создан ли сейчас)."""
    require(actor)
    require_confirmed(confirmed)
    if not isinstance(personal, bool):
        raise NoteError("personal must be stated explicitly: true or false")
    if not is_topic_key(topic_key) or topic_key not in await topic_names(s, [topic_key]):
        raise NotFound("no such topic")
    entity = entity_of(topic_key)
    owner = await _owner_person(s) if personal else None
    if personal and (owner is None or entity != owner):
        raise NoteError("a personal section requires the verified owner's person card")
    shown, norm = clean_title(title), norm_title(title)
    existing = (await s.execute(text(_SECTION + " WHERE topic_key = :key AND title_norm = :norm"),
                                {"key": topic_key, "norm": norm})).first()
    if existing is not None:
        if existing[3] and not _belongs_to_owner(existing, owner if personal else await _owner_person(s)):
            raise NotFound("no such section")
        if bool(existing[3]) != personal:
            raise Conflict("a section with this name exists with a different personal mark")
        return (await _views(s, actor, [existing]))[0], False
    try:
        async with s.begin_nested():
            row = (await s.execute(text(
                "INSERT INTO wiki_sections (topic_key, title, title_norm, personal, entity_id, created_by, created_at)"
                " VALUES (:key, :title, :norm, :personal, :entity, :who, :now) RETURNING id"),
                {"key": topic_key, "title": shown, "norm": norm, "personal": personal,
                 "entity": entity if personal else None, "who": actor.name, "now": utc_naive_now()})).one()
    except IntegrityError:
        raise Conflict("the section was created at the same moment; read it again") from None
    await _journal(s, actor, "section_create", row[0])
    return (await _views(s, actor, [await _section_row(s, row[0])]))[0], True


async def _checked_source(s: AsyncSession, actor: Actor, source: SourceIn) -> SourceIn:
    source = clean_source(source)
    if source.kind is not Source.EVENT:
        return source
    views = await _event_sources(s, actor.reader, [source.event_id])
    view = views.get(source.event_id)
    if view is None:
        raise NotFound("the source event is not available")
    fingerprint = _fingerprint(view)
    if source.event_fingerprint is not None and source.event_fingerprint != fingerprint:
        raise NotFound("the source event is not available")
    return replace(source, event_fingerprint=fingerprint)


async def _insert_version(s: AsyncSession, actor: Actor, note_id: str, version: int, kind: Kind, status: str,
                          body: str, source: SourceIn, reason: str | None) -> None:
    await s.execute(text(
        "INSERT INTO wiki_note_versions (note_id, version, kind, status, body, source_kind, source_event_id,"
        " source_label, source_event_fingerprint, confirmed, actor, reason, at)"
        " VALUES (:note, :version, :kind, :status, :body, :skind, :event, :label, :fingerprint,"
        " :confirmed, :actor, :reason, :at)"),
        {"note": note_id, "version": version, "kind": kind.value, "status": status, "body": body,
         "skind": source.kind.value, "event": source.event_id, "label": source.label,
         "fingerprint": source.event_fingerprint, "confirmed": True,
         "actor": actor.name, "reason": reason, "at": utc_naive_now()})


async def _reject_duplicate(s: AsyncSession, actor: Actor, section_id: int, key: str, source: SourceIn,
                            skip: str | None = None) -> None:
    row = (await s.execute(text(
        "SELECT note_id FROM wiki_notes WHERE section_id = :section AND dedupe = :key AND status = 'active'"
        " AND note_id <> :skip"), {"section": section_id, "key": key, "skip": skip or ""})).first()
    if row is not None:
        # До выдачи ID доступ к этой ревизии мог измениться после поиска или ожидания unique index.
        await _checked_source(s, actor, source)
        raise Duplicate(row[0])


async def add_note(s: AsyncSession, actor: Actor, section_id: int, kind: str, body: str, source: SourceIn, *,
                   confirmed: bool) -> NoteView:
    """Повтор текста, вида и точного источника в разделе возвращает номер доступной записи."""
    section = await _open_section(s, actor, section_id)
    require_confirmed(confirmed)
    parsed, text_ = clean_kind(kind), clean_body(body)
    origin = await _checked_source(s, actor, source)
    key = dedupe_key(parsed, text_, origin)
    await _reject_duplicate(s, actor, section[0], key, origin)
    note_id, now = secrets.token_hex(8), utc_naive_now()
    try:
        async with s.begin_nested():
            await s.execute(text(
                "INSERT INTO wiki_notes (note_id, section_id, kind, version, status, dedupe, created_at, updated_at)"
                " VALUES (:id, :section, :kind, 1, 'active', :key, :now, :now)"),
                {"id": note_id, "section": section[0], "kind": parsed.value, "key": key, "now": now})
            await _insert_version(s, actor, note_id, 1, parsed, "active", text_, origin, None)
    except IntegrityError:
        # Тот же текст записали одновременно: вторая запись не нужна.
        await _reject_duplicate(s, actor, section[0], key, origin)
        raise
    await _journal(s, actor, "note_add", section[0], note_id, 1)
    return await _one(s, actor, note_id)


async def _note_row(s: AsyncSession, actor: Actor, note_id: str) -> Any:
    require(actor)
    row = (await s.execute(text(_LATEST + " WHERE n.note_id = :id"), {"id": note_id})).first()
    if row is None:
        raise NotFound("no such note")
    await _open_section(s, actor, row[1])
    return row


async def _one(s: AsyncSession, actor: Actor, note_id: str) -> NoteView:
    row = await _note_row(s, actor, note_id)
    ids = [row[8]] if row[7] == Source.EVENT.value and row[10] is not None else []
    sources = await _event_sources(s, actor.reader, ids)
    view = _note(row, sources)
    if view is None:
        raise NotFound("the source event is not available")
    return view


async def _lock(s: AsyncSession, note_id: str, expected: int) -> None:
    """Версия сменится только у того, кто видел последнюю: условие в самом UPDATE, а не в чтении."""
    row = (await s.execute(text("SELECT version FROM wiki_notes WHERE note_id = :id"), {"id": note_id})).first()
    if row is None:
        raise NotFound("no such note")
    if row[0] != expected:
        raise Stale("the note was changed after the version you saw")


async def _advance(s: AsyncSession, note_id: str, expected: int, kind: Kind, status: str, key: str) -> None:
    done = await s.execute(text(
        "UPDATE wiki_notes SET version = :next, kind = :kind, status = :status, dedupe = :key, updated_at = :now"
        " WHERE note_id = :id AND version = :expected"),
        {"next": expected + 1, "kind": kind.value, "status": status, "key": key, "now": utc_naive_now(),
         "id": note_id, "expected": expected})
    if done.rowcount != 1:
        raise Stale("the note was changed after the version you saw")


async def edit_note(s: AsyncSession, actor: Actor, note_id: str, expected_version: int, body: str, *,
                    confirmed: bool, reason: str | None, kind: str | None = None,
                    source: SourceIn | None = None) -> NoteView:
    """Новая версия. Без `source` остаётся прежний, если он ещё доступен; без `kind` остаётся прежний вид."""
    row = await _note_row(s, actor, note_id)
    require_confirmed(confirmed)
    if row[4] != "active":
        raise Conflict("a retracted note cannot be edited; add a new one")
    await _lock(s, note_id, expected_version)
    parsed = clean_kind(kind) if kind else Kind(row[2])
    text_, why = clean_body(body), clean_reason(reason)
    previous = SourceIn(Source(row[7]), row[8], row[9], row[10])
    if source is None and previous.kind is Source.EVENT and previous.event_fingerprint is None:
        raise NotFound("the source event is not available")
    origin = await _checked_source(s, actor, source or previous)
    key = dedupe_key(parsed, text_, origin)
    await _reject_duplicate(s, actor, row[1], key, origin, skip=note_id)
    try:
        async with s.begin_nested():
            await _advance(s, note_id, expected_version, parsed, "active", key)
            await _insert_version(s, actor, note_id, expected_version + 1, parsed, "active", text_, origin, why)
    except IntegrityError:
        await _reject_duplicate(s, actor, row[1], key, origin, skip=note_id)
        raise Conflict("the same text was written at the same moment") from None
    await _journal(s, actor, "note_edit", row[1], note_id, expected_version + 1)
    return await _one(s, actor, note_id)


async def retract_note(s: AsyncSession, actor: Actor, note_id: str, expected_version: int, *, confirmed: bool,
                       reason: str) -> NoteView | None:
    """Отзыв: запись уходит из чтения и поиска, прежние версии и журнал остаются. Причина обязательна."""
    row = await _note_row(s, actor, note_id)
    require_confirmed(confirmed)
    why = clean_reason(reason, required=True)
    if row[4] != "active":
        raise Conflict("the note is already retracted")
    await _lock(s, note_id, expected_version)
    kind = Kind(row[2])
    source = SourceIn(Source(row[7]), row[8], row[9], row[10])
    if source.kind is Source.EVENT and source.event_fingerprint is None:
        raise NotFound("the source event is not available")
    source = await _checked_source(s, actor, source)
    await _advance(s, note_id, expected_version, kind, "retracted", f"retracted:{note_id}:{expected_version + 1}")
    await _insert_version(s, actor, note_id, expected_version + 1, kind, "retracted", row[6], source, why)
    await _journal(s, actor, "note_retract", row[1], note_id, expected_version + 1)
    return None


def _version(row: Any, sources: dict[int, EventView]) -> dict[str, Any]:
    """Версия записи. Источник закрыт — текст версии не отдаётся, как и в чтении раздела."""
    if row[4] == Source.EVENT.value:
        origin = _origin(sources.get(row[5]), row[10])
        if origin is None:
            return {"version": row[0], "kind": row[1], "status": row[2], "text": None, "actor": row[7],
                    "reason": None, "at": _when(row[9]), "source": {"kind": "event", "closed": True}}
    else:
        origin = {"kind": Source.OWNER_STATEMENT.value, "label": row[6]}
    return {"version": row[0], "kind": row[1], "status": row[2], "text": row[3], "actor": row[7],
            "reason": row[8], "at": _when(row[9]), "source": origin}


async def history(s: AsyncSession, actor: Actor, note_id: str) -> dict[str, Any]:
    """Все версии записи с источниками и причинами правок и журнал действий над ней. Текст — только читателю раздела."""
    row = await _note_row(s, actor, note_id)
    versions = (await s.execute(text(
        "SELECT version, kind, status, body, source_kind, source_event_id, source_label, actor, reason, at,"
        " source_event_fingerprint"
        " FROM wiki_note_versions WHERE note_id = :id ORDER BY version"), {"id": note_id})).all()
    sources = await _event_sources(
        s, actor.reader, (v[5] for v in versions if v[4] == Source.EVENT.value and v[10] is not None))
    journal = (await s.execute(text(
        "SELECT at, actor, action, version FROM wiki_journal WHERE note_id = :id ORDER BY id"),
        {"id": note_id})).all()
    return {"note_id": note_id, "section_id": row[1], "version": row[3], "status": row[4],
            "versions": [_version(v, sources) for v in versions],
            "journal": [{"at": _when(j[0]), "actor": j[1], "action": j[2], "version": j[3]} for j in journal]}


async def search_notes(s: AsyncSession, actor: Actor, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Действующие записи доступных разделов, где есть все слова запроса. Закрытых нет ни среди найденных, ни в счёте."""
    words = query.casefold().split()
    if not words:
        raise NoteError("query is empty")
    sections = await _views(s, actor, await _readable(s, actor), words=words)
    hits = [{"section_id": sec.id, "topic": sec.topic_key, "section": sec.title, "personal": sec.personal,
             "note": note} for sec in sections for note in sec.notes]
    return hits[:max(1, min(limit, MAX_PAGE))]
