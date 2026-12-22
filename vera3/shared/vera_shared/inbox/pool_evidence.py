"""Proof that every message behind a card is ordinary work of one project.

Only the owner's answer, the owner's source rule or a chat assigned to the project count. A name found in
the text, a default or a model guess never does. Anything missing or contradictory closes the card."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.policy import EVENT_KIND, resolve_project
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.projects.rules import chat_key

Body = dict[str, Any]
# Replies, finance and personal affairs are closed whatever the project is.
_ROLES = frozenset({"tech", "ops", "research", "linked"})
_CLOSED_REACTIONS = frozenset({"to_finance", "needs_owner", "security_alert"})
_MODEL_OUTAGE = "rule:model_unavailable"
_RESTRICTED = frozenset({"sim", "veranda"})
_NOTICE_FLAGS = ("bulk", "notification", "summary", "history", "from_me")
_NOTICE_KINDS = frozenset({"notification", "digest", "summary", "service"})
_FACT = re.compile(r"#event:([0-9]+)")


async def _body(db: AsyncSession, kind: str, ident: str) -> Body:
    row = await db.get(Item, (kind, ident))
    return row.body if row else {}


async def linked(db: AsyncSession, room: str, task_id: str, refs: Iterable[object]) -> set[int] | None:
    """Every message the server or an executor tied to this card. None if one cannot be identified."""
    found = [str(ref.get("ref")) for ref in refs if isinstance(ref, dict) and ref.get("kind") == "event"]
    if task_id.startswith("vera-inbox-"):
        found.append(task_id.removeprefix("vera-inbox-"))
    brief = await _body(db, "office_pm", task_id)
    found += [ref for ref in brief.get("sources", ()) if ref.isdecimal()]
    found += await db.scalars(select(Item.id).where(
        Item.kind == "inbox_receipt", Item.body["task_id"].as_string() == task_id))
    for text in await db.scalars(select(Message.body).where(
            Message.room == room, Message.task_id == task_id, Message.from_agent == "office_dashboard",
            Message.message_id.startswith("inbox-fact-"))):
        found += _FACT.findall(text) or [""]
    if not all(re.fullmatch(r"[1-9][0-9]{0,17}", ref) for ref in found):
        return None
    return {int(ref) for ref in found}


def _settled(receipt: Body, key: str) -> bool:
    """A finished decision of a working classifier, with an ordinary role and the card's project."""
    stamp = receipt.get("policy") or {}
    return (receipt.get("decision") == "action"
            and not any(receipt.get(flag) for flag in ("review", "security", "fallback", "project_rule"))
            and receipt.get("dispatcher_by") != _MODEL_OUTAGE
            and receipt.get("dispatcher_reaction") not in _CLOSED_REACTIONS
            and (receipt.get("role") or receipt.get("reaction")) in _ROLES
            and inbox_project_key(receipt.get("project")) == key
            and ("project" not in stamp or inbox_project_key(stamp["project"]) == key))


def _notice(meta: Body) -> bool:
    return (any(meta.get(flag) for flag in _NOTICE_FLAGS) or meta.get("kind") in _NOTICE_KINDS
            or meta.get("direction") in ("sent", "outgoing") or meta.get("author_role") == "self")


async def _guessed_chat(db: AsyncSession, meta: Body, key: str) -> bool:
    """sync_name_rules assigns chats by a word in the title. That is a guess, not membership."""
    rows = await db.execute(select(ProjectMembershipRow.project, ProjectMembershipRow.source).where(
        ProjectMembershipRow.kind == "chat", ProjectMembershipRow.key == str(chat_key(meta["chat_id"]))))
    return not any(inbox_project_key(project) == key and not source.startswith("name:")
                   for project, source in rows)


async def verified(db: AsyncSession, ident: int, key: str) -> list[str] | None:
    """What proves that this message is work of the project, or None."""
    event = await db.get(EventRow, ident)
    if not event or event.triage_status == "hidden":
        return None
    meta, ref = event.metadata_ or {}, str(ident)
    receipt, job = await _body(db, "inbox_receipt", ref), await _body(db, "inbox_job", ref)
    named = [body.get("project") for body in (meta, event.triage_metadata or {}, job)] + [event.project]
    if (_notice(meta) or not _settled(receipt, key) or job.get("tail")
            or any(isinstance(name, str) and inbox_project_key(name) in _RESTRICTED for name in named)
            or (await _body(db, CLARIFICATION, ref)).get("status") == "open"):
        return None
    choice = await resolve_project({"id": ident, "project": event.project, "meta": meta, "account": event.account,
                                    "source": event.source}, session=db)
    if choice.reason != "verified" or choice.project != key:
        return None
    # The owner answered about this very message. Every other proof needs triage to agree with it.
    if EVENT_KIND not in choice.evidence and (
            event.triage_status != "done" or inbox_project_key(event.project) != key):
        return None
    if choice.evidence == ["chat:" + key] and await _guessed_chat(db, meta, key):
        return None
    return choice.evidence
