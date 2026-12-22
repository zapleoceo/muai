"""Proof that every message behind a card is ordinary work of one project.

Only the owner's own answer about the message or a chat assigned to the project counts. A name found in the
text, a default, a model guess or an agent's answer never does. Anything missing or contradictory closes the card."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Inbox
from vera_shared.db.models_room import RoomMessageRow as Message
from vera_shared.inbox.clarification import KIND as CLARIFICATION
from vera_shared.inbox.policy import EVENT_KIND, SOURCE_KIND, resolve_project, source_identity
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
# Triage cannot name Office, Vera or academy. "other" is its only answer that does not contradict them.
_NEUTRAL = "other"
# A link to a message in the panel, also in its encoded form. A link without a number cannot be resolved.
_LINK = re.compile(r"(?:#|%23)(?:event|inbox)(?::|%3a)([0-9]*)", re.I)
# A message in its own service. The number of our copy is unknown, so the card stays closed.
_MESSENGER = re.compile(
    r"^(?:tg|slack|whatsapp):|(?:^|//)(?:[\w-]+\.)*(?:t\.me|telegram\.(?:me|org)|wa\.me|whatsapp\.com|slack\.com"
    r"|mail\.google\.com|outlook\.(?:com|live\.com|office\.com)|instagram\.com)(?:[:/?#]|$)", re.I)
# Marks that the server itself writes to refs. They never name a message.
_MARK = re.compile(r"(?:office|office_pm|owner_claim|owner_dispatch|dispatched|dispatch_attempts|dispatch_next_at"
                   r"|handoff_offered|handoff_offer_id|offer_retry|result_recipient):")
_UNRESOLVED = ""


async def _body(db: AsyncSession, kind: str, ident: str) -> Body:
    row = await db.get(Item, (kind, ident))
    return row.body if row else {}


def _pointed(ref: object) -> list[str]:
    """Numbers of the messages behind one reference. An empty string is a link that cannot be resolved."""
    if not isinstance(ref, dict):
        return [_UNRESOLVED]
    kind, value = ref.get("kind"), str(ref.get("ref") or "")
    if found := _LINK.findall(f"{value} {ref.get('excerpt') or ''}"):
        return found
    if kind in ("event", "voice_event"):
        return [value]
    ordinary = (kind == "jira" or (kind == "url" and not _MESSENGER.search(value))
                or (kind == "source" and _MARK.match(value)))
    return [] if ordinary else [_UNRESOLVED]


async def linked(db: AsyncSession, room: str, task_id: str, refs: Iterable[object],
                 texts: Iterable[str | None] = ()) -> set[int] | None:
    """Every message the server or an executor tied to this card. None if one cannot be identified."""
    found = [ident for ref in refs for ident in _pointed(ref)]
    for text in texts:
        found += _LINK.findall(text or "")
    if task_id.startswith("vera-inbox-"):
        found.append(task_id.removeprefix("vera-inbox-"))
    brief = await _body(db, "office_pm", task_id)
    found += [ref for ref in brief.get("sources", ()) if ref.isdecimal()]
    # Migration 091 copies the card number of every receipt here in the same transaction. The column is indexed.
    for kind, ref in await db.execute(select(Inbox.source_kind, Inbox.source_ref).where(Inbox.task_id == task_id)):
        if kind == "event":
            found.append(ref)
        elif not ref.startswith("studio-"):  # The owner's own request from Studio has no message behind it.
            found.append(_UNRESOLVED)
    for text in await db.scalars(select(Message.body).where(
            Message.room == room, Message.task_id == task_id, Message.from_agent == "office_dashboard",
            Message.message_id.startswith("inbox-fact-"))):
        found += _LINK.findall(text) or [_UNRESOLVED]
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


async def _by_owner(db: AsyncSession, kind: str, ident: str | None) -> bool:
    """An agent can answer through the Pult tools. An answer of unknown origin does not count either."""
    body = await _body(db, kind, ident) if ident else {}
    if "via_mcp" in body:
        return body["via_mcp"] is False
    # Answers saved before the mark existed: their question keeps the origin.
    return (await _body(db, CLARIFICATION, str(body.get("event_id")))).get("via_mcp") is False


async def verified(db: AsyncSession, ident: int, key: str) -> list[str] | None:
    """What proves that this message is work of the project, or None."""
    event = await db.get(EventRow, ident)
    if not event or event.triage_status == "hidden":
        return None
    meta, triage, ref = event.metadata_ or {}, event.triage_metadata or {}, str(ident)
    receipt, job = await _body(db, "inbox_receipt", ref), await _body(db, "inbox_job", ref)
    named = [body.get("project") for body in (meta, triage, job)] + [event.project]
    if (_notice(meta) or not _settled(receipt, key) or job.get("tail")
            or any(isinstance(name, str) and inbox_project_key(name) in _RESTRICTED for name in named)
            or (await _body(db, CLARIFICATION, ref)).get("status") == "open"):
        return None
    choice = await resolve_project({"id": ident, "project": event.project, "meta": meta, "account": event.account,
                                    "source": event.source}, session=db)
    if choice.reason != "verified" or choice.project != key:
        return None
    answers = {EVENT_KIND: ref, SOURCE_KIND: source_identity(event.source, event.account or "", meta)}
    proof = [name for name in choice.evidence if name not in answers or await _by_owner(db, name, answers[name])]
    # The owner answered about this very message.
    if EVENT_KIND in proof:
        return proof
    # Otherwise only an assigned chat counts. apply_project_override has already copied the chat's project to
    # event.project, so a private message in a work chat is visible only in the original answer of triage.
    if (event.triage_status != "done" or inbox_project_key(event.project) != key
            or triage.get("project") != _NEUTRAL
            or "chat:" + key not in proof or await _guessed_chat(db, meta, key)):
        return None
    return proof
