"""SQL приёма входящих: курсор, письма после курсора, журнал сигналов, карточки и запись."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db import studio_state as st
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_office_mail import OfficeMailCursorRow, OfficeMailItemRow
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.office import pm_intake
from vera_shared.office.mail_intake import ci_decision, ci_rules
from vera_shared.office.mail_intake.ci_github import REPO_NAME, SHA
from vera_shared.office.pm_estimates import MISSING_ESTIMATE, PREPARATION
from vera_shared.room.jira_only import is_jira_only
from vera_shared.room.messages import add_message
from vera_shared.room.personal import is_personal
from vera_shared.room.privacy import initial_mark
from vera_shared.room.qa import KINDS as QA_KINDS
from vera_shared.room.qa import system_repo
from vera_shared.room.source_kind import AGENT as EVENT_AGENT
from vera_shared.room.source_kind import SERVICE
from vera_shared.room.task_events import record_event
from vera_shared.room.task_status import LIVE_STATUSES

AGENT = "intake"
ROOM = "main"
SOURCE = "gmail"


async def cursor(s: AsyncSession, consumer: str) -> int | None:
    row = await s.get(OfficeMailCursorRow, consumer)
    return None if row is None else row.last_event_id


async def lock_cursor(s: AsyncSession, consumer: str) -> int | None:
    """Блокировка строки курсора: два прохода над одним письмом идут по очереди."""
    row = await s.get(OfficeMailCursorRow, consumer, with_for_update=True,
                      populate_existing=True)
    return None if row is None else row.last_event_id


async def set_cursor(s: AsyncSession, consumer: str, event_id: int, now: datetime) -> None:
    row = await s.get(OfficeMailCursorRow, consumer, with_for_update=True)
    if row is None:
        s.add(OfficeMailCursorRow(consumer=consumer, last_event_id=event_id, updated_at=now))
    elif event_id > row.last_event_id:
        row.last_event_id, row.updated_at = event_id, now


async def newest_event_id(s: AsyncSession) -> int:
    return (await s.scalar(select(func.max(EventRow.id)).where(EventRow.source == SOURCE))) or 0


@dataclass(frozen=True)
class Mail:
    id: int
    account: str
    sender: str | None
    subject: str | None


_sender = EventRow.metadata_["from"].as_string()
_subject = EventRow.metadata_["subject"].as_string()


async def events_after(s: AsyncSession, after_id: int, limit: int,
                       accounts: frozenset[str]) -> list[Mail]:
    """Только поля предварительного отбора. Не загружаем всю строку или весь JSON."""
    if not accounts:
        return []
    headers = select(EventRow.id, EventRow.account, _sender, _subject).where(
        EventRow.source == SOURCE, EventRow.id > after_id,
        func.lower(EventRow.account).in_(sorted(accounts)),
    ).order_by(EventRow.id).limit(limit)
    return [Mail(*row) for row in await s.execute(headers)]


async def mail_text(s: AsyncSession, mail: Mail) -> str | None:
    """Между отбором и чтением строка могла измениться."""
    return await s.scalar(select(EventRow.content_text).where(
        EventRow.source == SOURCE, EventRow.id == mail.id, EventRow.account == mail.account,
        _sender == mail.sender, _subject == mail.subject,
    ))


async def seen(s: AsyncSession, key: str, *, locked: bool = False) -> OfficeMailItemRow | None:
    """Вернуть ранее принятое решение вместе со ссылками, если сигнал уже проверен."""
    return await s.get(OfficeMailItemRow, key, with_for_update=locked, populate_existing=locked)


async def _repair_green_receipts(s: AsyncSession, key: str, reason: str, tasks: list[str]) -> None:
    receipts = await s.scalars(select(Item).where(
        Item.kind == "inbox_receipt", Item.body["ci_key"].as_string() == key).with_for_update())
    for receipt in receipts:
        body = receipt.body
        if (body.get("decision") == "memory" and body.get("ci_decision") == "ignored"
                and not body.get("task_id") and not body.get("task_ids")):
            receipt.body = {**body, "ci_reason": reason, "task_ids": tasks,
                            "task_id": tasks[0] if tasks else None,
                            "reason": ci_decision.reason_text("ignored", reason)}


async def bind_attempt(
    s: AsyncSession, event_id: int, key: str, decision: str, reason: str | None, tasks: list[str], now: datetime,
) -> bool:
    """Фиксируем проверенную попытку и для копии письма. В общий журнал не попадают реквизиты письма."""
    body = {"decision": "action" if decision in ci_decision.LINKED else "memory",
            "reaction": "ci", "id": str(event_id), "ci_key": key, "ci_decision": decision, "ci_reason": reason,
            "task_ids": tasks, "task_id": tasks[0] if tasks else None, "at": now.isoformat() + "Z",
            "reason": ci_decision.reason_text(decision, reason)}
    insert = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
    stmt = insert(Item).values(kind="inbox_receipt", id=str(event_id), body=body)
    return await s.scalar(stmt.on_conflict_do_update(
        index_elements=[Item.kind, Item.id], set_={"body": stmt.excluded.body},
        where=(Item.body["task_id"].as_string().is_(None)
               & (Item.body["decision"].as_string() == "pending"))).returning(Item.id)) is not None


async def add_item(s: AsyncSession, *, key: str, kind: str,
                   decision: str, reason: str | None, task_ids: list[str],
                   now: datetime, event_id: int | None = None, source_key: str | None = None,
                   data: dict[str, Any] | None = None) -> None:
    s.add(OfficeMailItemRow(key=key, kind=kind, event_id=event_id, source_key=source_key,
                              decision=decision, reason=reason, task_ids=task_ids, data=data,
                              created_at=now))
    await s.flush()


async def live_cards(s: AsyncSession, *, include_done: bool = False) -> list[RoomTaskRow]:
    """Живые проектные карточки без блокировки; ссылки сверяет вызывающий."""
    statuses = (*LIVE_STATUSES, "done") if include_done else LIVE_STATUSES
    rows = await s.scalars(select(RoomTaskRow).where(
        RoomTaskRow.room == ROOM, RoomTaskRow.status.in_(statuses),
    ).order_by(RoomTaskRow.task_id))
    return [row for row in rows if not is_personal(row)]


async def lock_card(s: AsyncSession, task_id: str, *, include_done: bool = False) -> RoomTaskRow | None:
    """Под блокировкой заново сверяем, что карточка живая и проектная."""
    row = await s.get(RoomTaskRow, (ROOM, task_id), with_for_update=True,
                      populate_existing=True)
    statuses = (*LIVE_STATUSES, "done") if include_done else LIVE_STATUSES
    return row if row is not None and row.status in statuses and not is_personal(row) else None


async def failures(s: AsyncSession, task_id: str) -> list[RoomTaskEventRow]:
    """События падений на карточке по порядку."""
    return list((await s.execute(select(RoomTaskEventRow).where(
        RoomTaskEventRow.room == ROOM, RoomTaskEventRow.task_id == task_id,
        RoomTaskEventRow.kind == "ci_failed", RoomTaskEventRow.agent == AGENT,
    ).order_by(RoomTaskEventRow.id))).scalars())


async def close_card(s: AsyncSession, row: RoomTaskRow, *, fencing: int, data: dict[str, Any],
                     to_agent: str | None) -> None:
    """Запись о закрытии с доказательством и весть бывшему держателю."""
    await record_event(s, room=row.room, task_id=row.task_id, kind="done", agent=AGENT,
                       fencing_token=fencing, text=row.note,
                       data={"status": "done", "incident": data}, source_kind=SERVICE)
    if to_agent:
        await add_message(s, room=row.room,
                          message_id=_message_id("closed", row.task_id, to_agent),
                          from_agent=AGENT, to_agent=to_agent, task_id=row.task_id,
                          body=row.note, status="info")


def _message_id(key: str, task_id: str, to_agent: str) -> str:
    digest = hashlib.sha256(f"{key}|{task_id}|{to_agent}".encode()).hexdigest()[:32]
    return f"intake-{digest}"


async def mark_failure(s: AsyncSession, row: RoomTaskRow, *, key: str, text: str,
                       data: dict[str, Any], to_agent: str | None) -> RoomTaskEventRow:
    """Событие на карточке и, если есть кому, сообщение-побудка — в одной транзакции."""
    event = await record_event(s, room=row.room, task_id=row.task_id, kind="ci_failed", agent=AGENT,
                       fencing_token=row.fencing_token, text=text, data=data,
                       source_kind=SERVICE)
    if to_agent:
        await add_message(s, room=row.room, message_id=_message_id(key, row.task_id, to_agent),
                          from_agent=AGENT, to_agent=to_agent, task_id=row.task_id,
                          body=text, status="request")
    return event


async def open_card(s: AsyncSession, *, task_id: str, title: str, project: str,
                    refs: list[dict[str, str]], next_action: str,
                    now: datetime) -> RoomTaskRow | None:
    """None — задача IT STEP: ведётся только в Jira, карточка не заводится."""
    if is_jira_only(project, task_id):
        return None
    row = RoomTaskRow(room=ROOM, task_id=task_id, title=title, created_by=AGENT,
                      status="open", fencing_token=0, paths=[], project=project,
                      refs=[*refs, {"kind": "source", "ref": "office_pm:" + task_id}],
                      next_action=next_action, created_at=now, updated_at=now,
                      auto_pickup=False, responsible="PM", waiting_reason=MISSING_ESTIMATE,
                      personal=await initial_mark(s, project, task_id, refs))
    s.add(row)
    await record_event(s, room=ROOM, task_id=task_id, kind="created", agent=AGENT, text=title,
                       source_kind=SERVICE)
    return row


async def prepare_ci(row: RoomTaskRow, event: RoomTaskEventRow, goal: str) -> None:
    """A verified incident already has one Room card; PM must finish its estimate before issuing."""
    key = await pm_intake.enqueue(task_id=row.task_id, project=row.project, title=row.title,
                                  goal=goal, trusted=False)
    if key != row.task_id:
        raise ValueError("CI incident already prepared under a different key")
    doc = await st.find(pm_intake.KIND, key)
    if doc is None:
        raise ValueError("CI incident PM intake missing")
    await st.put(pm_intake.KIND, key, dict(doc, ci_event_id=event.id, estimate_pending=True,
                                          stage=PREPARATION, responsible="PM", reason=MISSING_ESTIMATE))


async def current_qa(s: AsyncSession, ids: list[str]) -> dict[str, dict]:
    """The latest *current* QA revision, not an old submission found in the journal."""
    if not ids:
        return {}
    e = RoomTaskEventRow
    last = select(func.max(e.id)).where(e.room == ROOM, e.task_id.in_(ids),
                                        e.kind.in_(QA_KINDS)).group_by(e.task_id)
    return {task_id: data for task_id, data in await s.execute(
        select(e.task_id, e.data).where(e.id.in_(last), e.kind != "qa_required",
                                       e.source_kind.in_((EVENT_AGENT, SERVICE)))) if isinstance(data, dict)}



def development_project_matches(card: RoomTaskRow, repo: str) -> bool:
    canonical = system_repo(card.project)
    return ((card.project or "").casefold() == ci_rules.project_of(repo).casefold()
            or bool(canonical and repo.casefold() == f"zapleoceo/{canonical}".casefold()))


def qa_pull_matches(card: RoomTaskRow, repo: str, prs: list[int] | tuple[int, ...],
                    revision: dict | None) -> bool:
    revision = revision or {}
    short, sha = str(revision.get("repo", "")).casefold(), revision.get("sha")
    return (revision.get("project") == card.project
            and str(system_repo(card.project) or "").casefold() == short
            and f"zapleoceo/{short}" == repo.casefold()
            and type(revision.get("pr")) is int and revision["pr"] in prs
            and isinstance(sha, str) and bool(SHA.fullmatch(sha)))


def qa_matches(card: RoomTaskRow, repo: str, sha: str, prs: list[int] | tuple[int, ...],
               revision: dict | None) -> bool:
    return qa_pull_matches(card, repo, prs, revision) and (revision or {}).get("sha") == sha


async def linked_development(s: AsyncSession, data: dict, *, incident_id: str) -> str | None:
    """Before PM issues, recheck the verified failure against *current* live, non-incident work."""
    name, sha, prs = data.get("repo"), data.get("head_sha"), data.get("prs")
    if (not isinstance(name, str) or not REPO_NAME.fullmatch(name)
            or not isinstance(sha, str) or not SHA.fullmatch(sha)
            or not isinstance(prs, list) or not all(type(n) is int and n > 0 for n in prs)
            or not all(type(data.get(k)) is int and data[k] > 0 for k in ("run_id", "run_attempt"))):
        return None
    wanted = ci_rules.verified_targets(name, data["run_id"], data["run_attempt"], sha, prs)

    def candidate(row: RoomTaskRow) -> bool:
        # A follow-up (e.g. device acceptance) can cite the same PR but waits for this fix.
        return (row.created_by != AGENT and not is_personal(row) and development_project_matches(row, name)
                and incident_id not in (row.depends_on or ()))

    def matches(row: RoomTaskRow, revision: dict | None) -> bool:
        return candidate(row) and (ci_rules.refers_to(row.refs, wanted) or qa_matches(row, name, sha, prs, revision))

    cards = [row for row in await live_cards(s) if candidate(row)]
    revisions = await current_qa(s, [row.task_id for row in cards])
    for row in cards:
        if matches(row, revisions.get(row.task_id)):
            current = await lock_card(s, row.task_id)
            if current and matches(current, (await current_qa(s, [row.task_id])).get(row.task_id)):
                return row.task_id
    return None
