"""Проекции Веры и связи с карточкой без копирования входящего текста в Офис."""
from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from itertools import chain
from typing import Any

from sqlalchemy import JSON, String, and_, case, cast, func, literal, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventEmbeddingRow, JsonType, ProjectMembershipRow
from vera_shared.db.models import EventRow as E
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_graph_entities import EntityRow
from vera_shared.db.models_links import EventEntityRow as Link
from vera_shared.db.models_office_mail import OfficeMailItemRow as Mail
from vera_shared.db.models_room import RoomTaskRow as Task
from vera_shared.db.models_voice import VoiceCommandRow as Voice
from vera_shared.events.visibility import HIDDEN_STATUS
from vera_shared.office.intake_common import office_room
from vera_shared.projects.rules import OWNER_TG_ID
from vera_shared.projects.source_identity import (
    VERANDA_MAIL_FIELDS,
    veranda_mail_pattern,
)
from vera_shared.redact_view import redact_view
from vera_shared.telegram_accounts import telegram_account
from vera_shared.telegram_peer import marked_chat_id, stored_chat_ids

from dashboard.console.areas import area_of, load_rules
from dashboard.console.inbox.policy import CHANNELS, LINKED, STEP_HINTS, Row
from dashboard.console.inbox.selection import presence
from dashboard.console.inbox.store import (
    JOB,
    direct_receipts,
    job_delegated_event,
    job_holds_event,
    receipt_join,
)
from dashboard.console.project_filter import DisplayScope

RECEIPT = "inbox_receipt"
# Шире policy.STEP: база только отсеивает заведомо чужое, решает policy.work по самому значению.
# re.I в Python считает ſ, İ и ı теми же буквами s и i, Postgres — нет.
_MAYBE_STEP = "(?i)" + "it[ ._-]?step|sintegrum|sinhrm|sintos|sinos|sin-|step-".replace("s", "[sſ]").replace("i", "[iİı]")
_OPEN = ("open", "in_progress", "blocked")
_REFS: ContextVar[dict | None] = ContextVar("inbox_open_refs", default=None)


async def pending_ci(ident: int, body: Row) -> None:
    """Более поздняя запись ожидающего состояния не затирает транзакцию приёма почты."""
    async with get_session() as s:
        insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        stmt = insert(Item).values(kind=RECEIPT, id=str(ident), body={**body, "id": str(ident)})
        await s.execute(stmt.on_conflict_do_nothing(index_elements=[Item.kind, Item.id]))


async def work_chats() -> set[str]:
    m = ProjectMembershipRow
    async with get_session() as s:
        return set(await s.scalars(select(m.key).where(m.project == "itstep", m.kind == "chat")))


async def events(*, since: datetime | None = None, before: tuple[datetime, int] | None = None,
                 missing_job_since: datetime | None = None,
                 sources: tuple[str, ...] = CHANNELS, term: str = "", limit: int | None = None,
                 ident: int | None = None, pending_only: bool = False, dispatch: bool = False,
                 unified_since: datetime | None = None, detail: bool = False, wa: str | None = None,
                 oldest: bool = False, project: str = "", ids: list[int] | None = None,
                 specialists_only: bool = False, tg: str | None = None, scope: DisplayScope | None = None,
                 text: bool = True) -> list[Row]:
    """`text=False`: текст приходит только там, где в нём может быть IT STEP."""
    receipt = receipt_join()
    cols = [E.id, E.received_at, E.source, E.account, E.project, E.occurred_at.label("at"), E.nature,
            E.importance, E.metadata_.label("meta"), E.triage_status.label("status"),
            E.triage_metadata.label("triage"), receipt.body.label("receipt")]
    if detail and ident is not None:
        cols.extend([E.content_text.label("content"), E.transcript_text, E.source_event_id,
                     E.content_extra.label("extra")])
    elif not text:
        cols.append(_maybe_step_text().label("content"))
    else:
        cols.append(func.substr(E.content_text, 1, 4000).label("content"))
    stmt = select(*cols).select_from(E).outerjoin(receipt.target, receipt.on).where(E.triage_status != HIDDEN_STATUS, E.source.in_(sources))
    if missing_job_since is not None:
        # The writer still owns KV even when the dashboard reads the mirror.
        recorded = select(Item.id).where(
            Item.kind.in_((JOB, RECEIPT)), Item.id == cast(E.id, String)
        ).exists()
        stmt = stmt.where(E.received_at >= missing_job_since, receipt.body.is_(None), ~recorded)
    if tg:
        stmt = stmt.where(E.source == "telegram", func.coalesce(E.account, "userbot") == telegram_account(tg))
    if wa:
        # Pre-multi-account history belongs to the original slot.
        slot = func.coalesce(E.metadata_["whatsapp_slot"].as_string(), "primary")
        stmt = stmt.where(E.source == "whatsapp", slot == wa)
    if since:
        stmt = stmt.where(E.occurred_at >= since)
    if before:
        at, key = before
        comparison = (E.occurred_at > at, E.id > key) if oldest else (E.occurred_at < at, E.id < key)
        stmt = stmt.where(or_(comparison[0], and_(E.occurred_at == at, comparison[1])))
    if term:
        stmt = stmt.where(E.content_text.icontains(term, autoescape=True))
    if ident is not None:
        stmt = stmt.where(E.id == ident)
    if ids is not None:
        stmt = stmt.where(E.id.in_(ids))
    if project:
        stmt = stmt.where(E.project.is_(None) if project == "-" else E.project == project)
    if scope and (scope.area or scope.project):
        # Keep possible mail overrides and work events until classify() can check the actual row.
        conditions = [scope.predicate(E.project, include_unknown=True)]
        pattern = veranda_mail_pattern()
        if scope.matches("veranda") and pattern != "a^":
            fields = (E.account, *(E.metadata_[key].as_string() for key in VERANDA_MAIL_FIELDS))
            conditions.append(and_(E.source == "gmail", or_(*(
                func.lower(func.coalesce(field, "")).regexp_match(pattern) for field in fields
            ))))
        stmt = stmt.where(or_(*conditions))
    if pending_only:
        stmt = stmt.where(or_(E.triage_status.in_(("pending", "processing", "error", "media_pending")),
                              receipt.body["decision"].as_string() == "pending"))
    if dispatch:
        # Linked-device history is for context, even when triage detects a request.
        stmt = stmt.where(or_(E.source.not_in(LINKED), E.metadata_["history"].as_boolean().is_not(True)))
        # Расширяем охват только для новых сообщений. Ранее выбранные задания не теряются.
        # A fast job owns the event until it delegates to a specialist or finishes.
        cfg = aliased(Item)
        active = select(cfg.id).where(cfg.kind == "inbox", cfg.id == "config",
                                      cfg.body["fast_dispatch"].as_boolean().is_(True)).exists()
        stmt = stmt.where(job_delegated_event() if specialists_only else ~active | ~job_holds_event())
        candidate = E.triage_metadata["needs_action"].as_boolean().is_(True)
        if unified_since:
            candidate = or_(candidate, E.occurred_at >= unified_since)
        stmt = stmt.where(or_(receipt.body.is_(None), receipt.body["decision"].as_string() == "pending"),
                          E.triage_status == "done", candidate)
    async with get_session() as s:
        ordering = (E.occurred_at.asc(), E.id.asc()) if oldest else (E.occurred_at.desc(), E.id.desc())
        result = await s.execute(stmt.order_by(*ordering).limit(limit))
        return [dict(r) for r in result.mappings()]


def _maybe_step_text() -> Any:
    snippet = func.substr(E.content_text, 1, 4000)
    return case((snippet.regexp_match(_MAYBE_STEP), snippet))


def _pack(dialect: str, fields: Row) -> Any:
    """Поля одним JSON-объектом: группировать и передавать его дешевле, чем два десятка колонок."""
    if dialect == "postgresql":
        return func.jsonb_build_object(*chain.from_iterable(fields.items()), type_=JsonType)
    # SQLite забывает, что значение из CASE — JSON, и вложил бы его строкой.
    return func.json_object(*chain.from_iterable(
        (key, func.json(value) if isinstance(value.type, JSON) else value) for key, value in fields.items()),
        type_=JsonType)


def _field(column: Any, key: str) -> Any:
    """`column -> key`: `column[key]` в SQLite превращает true в 1, а правила их различают."""
    return column.op("->", return_type=JsonType)(literal(key, String))


def _day_facts(dialect: str, decision: Any) -> Any:
    """Всё, что читают policy.visible, work, classify и veranda_mail, и ничего уникального сверх этого.

    Текст, тема и адреса приходят, только если в событии может быть IT STEP либо адрес Веранды: решение
    по ним принимает policy, а база лишь отсеивает заведомо пустое.
    """
    meta, triage = E.metadata_, E.triage_metadata
    telegram, zero = E.source == "telegram", E.importance == 0
    owner = meta["sender_id"].as_string().contains(str(OWNER_TG_ID))
    text = func.substr(E.content_text, 1, 4000)
    signals = _field(triage, "signals")
    pattern = veranda_mail_pattern()
    common = {"source": E.source, "account": E.account, "project": E.project, "status": E.triage_status,
              "importance": case((zero, 0)), "needs_action": _field(triage, "needs_action"), "decision": decision,
              "sender_id": case((and_(telegram, owner), _field(meta, "sender_id"))),
              **{key: case((telegram, _field(meta, key))) for key in ("chat_id", "sender_username", "chat_username")},
              **{key: _field(meta, key) for key in ("role", "private", "direction", "author_role", "from_me", "history",
                                            "channel_kind", "channel_name")}}
    plain = {**common, "signals": case((zero, signals)), "chat_title": case((telegram, _field(meta, "chat_title")))}
    if pattern != "a^":
        plain |= {key: case((and_(E.source == "gmail", func.lower(meta[key].as_string()).regexp_match(pattern)),
                             _field(meta, key))) for key in VERANDA_MAIL_FIELDS}
    whole = {**common, "signals": signals, "content": text,
             **{key: _field(meta, key) for key in (*STEP_HINTS, *VERANDA_MAIL_FIELDS)}}
    # Текст отдельно: приклеивать к нему короткие поля дороже, чем проверить дважды.
    hints: Any = literal("", String)
    for value in (*(meta[key].as_string() for key in STEP_HINTS), triage["signals"].as_string()):
        hints = hints + " " + func.coalesce(value, "")
    step = or_(text.regexp_match(_MAYBE_STEP), hints.regexp_match(_MAYBE_STEP))
    return case((step, _pack(dialect, whole)), else_=_pack(dialect, plain))


async def day_groups(since: datetime, sources: tuple[str, ...]) -> list[Row]:
    """События с `since`, сложенные по `_day_facts`: строка как у `events`, `n` — сколько их, `at` — последнее."""
    receipt = receipt_join()
    async with get_session() as s:
        facts = _day_facts(s.bind.dialect.name, _field(receipt.body, "decision"))
        rows = (select(facts.label("facts"), E.occurred_at).select_from(E).outerjoin(receipt.target, receipt.on)
                .where(E.triage_status != HIDDEN_STATUS, E.source.in_(sources), E.occurred_at >= since)).subquery()
        found = await s.execute(select(rows.c.facts, func.max(rows.c.occurred_at), func.count())
                                .group_by(rows.c.facts))
        return [{**facts, "meta": facts, "triage": facts, "at": at, "n": n,
                 "receipt": {"decision": facts["decision"], "reason": ""} if facts["decision"] else None}
                for facts, at, n in found]


async def first_origin(ids: list[int]) -> tuple[str, datetime] | None:
    """Канал и время самого раннего видимого события, без содержимого."""
    if not ids:
        return None
    async with get_session() as s:
        row = (await s.execute(select(E.source, E.occurred_at).where(
            E.id.in_(ids), E.triage_status != HIDDEN_STATUS).order_by(E.occurred_at, E.id).limit(1))).first()
    return (row.source, row.occurred_at) if row else None


async def details(ids: list[int], keys: list[str]) -> tuple[set[int], dict, dict]:
    indexed, context, tasks = set(), {}, {}
    async with get_session() as s:
        if ids:
            indexed = set(await s.scalars(select(EventEmbeddingRow.event_id).where(
                EventEmbeddingRow.event_id.in_(ids))))
            links = await s.execute(select(Link.event_id, EntityRow.id, EntityRow.name)
                                    .join(EntityRow, EntityRow.id == Link.entity_id)
                                    .where(Link.event_id.in_(ids), Link.scope_ok.is_(True))
                                    .distinct())
            for event, ident, name in links:
                context.setdefault(event, []).append({"id": str(ident), "title": redact_view(name)})
        if keys:
            rows = await s.scalars(select(Task).where(Task.room == office_room(), Task.task_id.in_(keys)))
            rules = load_rules()
            tasks = {r.task_id: {"room": r.room, "task_id": r.task_id, "title": redact_view(r.title or r.task_id),
                                 "state": r.status, "responsible": r.responsible, "holder": None}
                     for r in rows if area_of(r, rules) == "personal"}
    return indexed, context, tasks


async def direct_decisions(since: datetime | None = None) -> dict[str, str]:
    """`since` — создание самой старой карточки ленты: уточнение пишется только в уже открытую."""
    query = select(Item.body).where(
        Item.kind == "office_tg_update", Item.body["room"].as_string() == office_room())
    if since is not None:
        # body.at — utc isoformat, строки сравниваются в том же порядке, что и время.
        query = query.where(Item.body["at"].as_string() >= since.isoformat())
    async with get_session() as s:
        rows = await s.execute(direct_receipts())
        decisions = {key: body["reason"] for key, body in rows}
        updates = await s.scalars(query.order_by(Item.body["at"].as_string()))
        for update in updates:
            decisions[update["task_id"]] = update["reason"]
        return decisions


async def existing(ids: list[int]) -> dict[int, str]:
    if not ids:
        return {}
    async with get_session() as s:
        links = await s.execute(select(Voice.event_id, Voice.task_id).where(
            Voice.event_id.in_(ids), Voice.task_id.is_not(None)))
        linked = dict(links.all())
        for key, tasks in await s.execute(select(Mail.event_id, Mail.task_ids).where(Mail.event_id.in_(ids))):
            if tasks and isinstance(tasks[0], str):
                linked[key] = tasks[0]
    refs = await obligation_refs(ids)
    return {**{n: next(iter(items)) for n, items in refs.items() if len(items) == 1}, **linked}


async def finished(ids: list[int]) -> set[int]:
    """События, по которым карточка уже закрыта или отменена: владельцу по ним решать нечего."""
    linked = await existing(ids)
    keys = {ident: linked.get(ident, f"vera-inbox-{ident}") for ident in ids}
    if not keys:
        return set()
    async with get_session() as s:
        over = set(await s.scalars(select(Task.task_id).where(
            Task.room == office_room(), Task.task_id.in_(keys.values()), Task.status.in_(("done", "cancelled")))))
    return {ident for ident, key in keys.items() if key in over}


async def voice_owned(ident: int) -> bool:
    """Поручение ведёт голосовая очередь: она сама открывает карточку и спрашивает владельца."""
    async with get_session() as s:
        return await s.scalar(select(Voice.command_id).where(
            Voice.event_id == ident, Voice.help_state.is_not(None)).limit(1)) is not None


async def available(now: datetime) -> dict[str, str]:
    """Присутствие подтверждается недавним сообщением самой сессии с маршрутом обратной связи."""
    active, load = await presence(now)
    return {name: agent for name, agent in active.items() if not load[name]}


async def neighbours(rows: list[Row], days: int = 7) -> list[Row]:
    """Только диалоги из текущей пачки, включая ответы владельца и уже разобранные реплики."""
    terms = []
    for r in rows:
        m = r["meta"] or {}
        if r["source"] == "telegram":
            peer = marked_chat_id(m)
            if peer is not None:
                terms.append(and_(E.source == "telegram", E.account == r["account"],
                                  cast(E.metadata_["chat_id"].as_string(), String).in_(stored_chat_ids(peer))))
            continue
        for key in ("chat_id", "thread_id", "meeting_id", "session_id", "subject"):
            value = m.get(key)
            if not value:
                continue
            field = E.metadata_[key].as_string()
            terms.append(and_(E.source == r["source"], E.account == r["account"], cast(field, String) == str(value)))
            break
    if not terms:
        return []
    start = min(r["at"] for r in rows) - timedelta(days=days)
    receipt = receipt_join()
    stmt = (select(E.id, E.source, E.account, E.occurred_at.label("at"), E.project, E.metadata_.label("meta"),
                   E.triage_metadata.label("triage"), func.substr(E.content_text, 1, 600).label("content"),
                   receipt.body.label("receipt"))
            .select_from(E).outerjoin(receipt.target, receipt.on)
            .where(E.triage_status != HIDDEN_STATUS, E.occurred_at >= start,
                   E.id.not_in([r["id"] for r in rows]), or_(*terms))
            .order_by(E.occurred_at.desc()).limit(1000))
    async with get_session() as s:
        return [dict(r) for r in (await s.execute(stmt)).mappings()]


@contextmanager
def shared_refs() -> Iterator[None]:
    """Один разбор ссылок открытых карточек на весь запрос ленты: obligation_refs берёт его готовым."""
    token = _REFS.set({"lock": asyncio.Lock()})
    try:
        yield
    finally:
        _REFS.reset(token)


async def _scan_refs() -> dict[str, set[str]]:
    """Номер события (строкой) → личные открытые карточки, которые на него ссылаются."""
    index: dict[str, set[str]] = {}
    async with get_session() as s:
        rows = await s.scalars(select(Task).where(Task.room == office_room(), Task.status.in_(_OPEN)))
        rules = load_rules()
        for task in rows:
            if not task.refs or area_of(task, rules) != "personal":
                continue
            for ref in task.refs:
                if isinstance(ref, dict) and ref.get("kind") == "event":
                    index.setdefault(str(ref.get("ref")), set()).add(task.task_id)
    return index


async def _open_refs() -> dict[str, set[str]]:
    cache = _REFS.get()
    if cache is None:
        return await _scan_refs()
    async with cache["lock"]:
        if "index" not in cache:
            cache["index"] = await _scan_refs()
    return cache["index"]


async def obligation_refs(ids: list[int]) -> dict[int, set[str]]:
    if not ids:
        return {}
    index = await _open_refs()
    return {n: set(index[key]) for key, n in {str(n): n for n in ids}.items() if key in index}


async def outstanding(keys: set[str] | None = None) -> dict[str, str]:
    async with get_session() as s:
        query = select(Task).where(
            Task.room == office_room(), Task.status.in_(("open", "in_progress", "blocked"))
        ).order_by(Task.updated_at.desc())
        items = await s.scalars(query.where(Task.task_id.in_(keys)) if keys is not None else query.limit(100))
        rules = load_rules()
        return {r.task_id: redact_view(r.title or "")[:115] for r in items
                if area_of(r, rules) == "personal"}


async def card_facts(keys: set[str]) -> dict[str, Row]:
    """Открытые личные карточки: заголовок и последний записанный факт."""
    if not keys:
        return {}
    async with get_session() as s:
        items = await s.scalars(select(Task).where(
            Task.room == office_room(), Task.status.in_(("open", "in_progress", "blocked")), Task.task_id.in_(keys)))
        rules = load_rules()
        return {r.task_id: {"title": redact_view(r.title or "")[:115],
                            "last": redact_view(r.last_progress_text or "")[:150]}
                for r in items if area_of(r, rules) == "personal"}


async def earlier(when: datetime) -> bool:
    async with get_session() as s:
        return (await s.scalar(select(E.id).where(E.occurred_at < when)
                               .order_by(E.occurred_at.desc()).limit(1))) is not None
