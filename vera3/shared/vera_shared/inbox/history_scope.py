"""Project boundaries for automatic replay only. Never infer ownership from message text."""
from __future__ import annotations

from collections import defaultdict

from sqlalchemy import String, cast, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.models import EventRow as Event
from vera_shared.db.models import ProjectMembershipRow as Member
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_inbox import InboxItemRow as Mirror
from vera_shared.inbox.contracts import RECEIPT
from vera_shared.inbox.limits import INPUT
from vera_shared.inbox.policy import EVENT_KIND, SOURCE_KIND, source_identity
from vera_shared.inbox.project_rules import inbox_project_key
from vera_shared.projects.rules import chat_key
from vera_shared.projects.source_identity import is_sepay_sender, is_veranda_mail


def _restricted(value: object) -> bool:
    return isinstance(value, str) and inbox_project_key(value) in {"sim", "veranda"}


def protected_facts(body: object) -> bool:
    if not isinstance(body, dict):
        return False
    return (_restricted(body.get("project"))
            or body.get("project_rule") in ("veranda_mail", "veranda_sepay")
            or any(isinstance(stamp, dict) and _restricted(stamp.get("project"))
                   for stamp in (body.get("policy"), body.get("passport"))))


async def excluded(db: AsyncSession, ids: list[int], *, lock: bool = False) -> set[int]:
    """Check every independent attribution, even when another one has higher routing priority."""
    key = cast(Event.id, String)
    query = (select(Event.id, Event.project, Event.source, Event.account, Event.metadata_,
                    Event.triage_metadata, Mirror.kv_receipt, Mirror.kv_job)
             .outerjoin(Mirror, (Mirror.source_kind == "event") & (Mirror.source_ref == key))
             .where(Event.id.in_(ids)))
    if lock:
        query = query.with_for_update(of=Event)
    # Missing events are not eligible. Resolve identities in batches, not per message.
    denied = set(ids)
    refs: dict[tuple[str, str], set[int]] = defaultdict(set)
    chats: dict[str, set[int]] = defaultdict(set)
    for ident, project, source, account, meta, triage, receipt, job in await db.execute(query):
        meta = meta or {}
        if (_restricted(project) or any(map(protected_facts, (meta, triage, receipt, job)))
                or is_veranda_mail(source, account, meta) or is_sepay_sender(source, meta)):
            continue
        if source == "telegram" and meta.get("chat_id"):
            try:
                chats[str(chat_key(meta["chat_id"]))].add(ident)
            except (TypeError, ValueError):
                continue
        denied.remove(ident)
        for kind in (EVENT_KIND, RECEIPT, INPUT):
            refs[kind, str(ident)].add(ident)
        if identity := source_identity(source, account or "", meta):
            refs[SOURCE_KIND, identity].add(ident)
    if refs:
        docs = select(Item.kind, Item.id, Item.body).where(tuple_(Item.kind, Item.id).in_(list(refs)))
        for kind, ref, body in await db.execute(docs):
            if protected_facts(body):
                denied.update(refs[kind, ref])
    if chats:
        memberships = select(Member.key, Member.project).where(Member.kind == "chat", Member.key.in_(list(chats)))
        for chat, project in await db.execute(memberships):
            if _restricted(project):
                denied.update(chats[chat])
    return denied
