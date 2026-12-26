"""Whom a message of a Telegram group is addressed to by @username: the owner, or somebody else."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import timedelta

from sqlalchemy import Select, func, select
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_graph import EntityAliasRow as Alias
from vera_shared.db.models_graph import EntityRow
from vera_shared.links.context_data import owner_entity_id
from vera_shared.links.matcher_text import USERNAME, WORD, name_keys, same_word
from vera_shared.links.name_forms import group_forms
from vera_shared.links.nicknames import active_rules
from vera_shared.telegram_accounts import foreign_accounts
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import doubts, mark_read_gate
from dashboard.console.inbox.policy import Row
from dashboard.console.inbox.routing_gate import is_request
from dashboard.event_text import parse_content

log = logging.getLogger(__name__)
READ_S = 2.0
OWNER, OTHER = "owner", "other"
OWN_WINDOW = timedelta(days=365)
ASKS = ("needs_owner", "reply_needed")
ASKED = "В группе обращаются к владельцу по нику. Нужен ли ответ?"
TO_OTHER = "обращение к другому"
_NOT_NAMES = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\S+|\b[\w-]+(?:\.[\w-]+)+/\S*", re.I)
_NICK = r"@[A-Za-z0-9_]{4,32}(?!\w)"
_AND = r"(?:и|та|і|and|&|\+)"
# The address opens the message: one or several usernames in a row.
_ADDRESS = re.compile(rf"\W*?(?P<to>{_NICK}(?:(?:\s*,\s*|\s+)(?:{_AND}\s+)?{_NICK})*)(?P<rest>.*)", re.I | re.S)
# "and" adds somebody without a username, a dash tells about the account.
_MORE = re.compile(rf"\s*,?\s*(?:{_AND}\s|[-–—])", re.I)
# A tag of the whole group and words about several people or about the owner without a name.
_TAGS = frozenset({"everyone", "everybody", "channel", "here", "group", "chat", "team", "online", "admin", "admins"})
_SHARED = re.compile(r"\b(?:все|всем|всех|всеми|всі|всім|усі|усім|остальн\w*|решта|ребят\w*|коллег\w*|народ|хозя\w+|шеф\w*|босс?\w{0,2}"
                     r"|начальник\w*|everyone|everybody|all|guys|team|boss|owner)\b", re.I)
# What the owner reads himself, whoever is addressed: a threat, the owner's own words, a command to Vera.
_ALARMS = frozenset({"anomaly", "security_alert"})
_OWN_SOURCES = frozenset({"voice_command", "manual", "vera_chat"})


async def _owner() -> tuple[str | None, set[str], list[str], list[str]] | None:
    """The username, the forms of the names, the nicknames and all Telegram ids of the owner kept in the graph."""
    ident = await owner_entity_id()
    if ident is None:
        return None
    async with get_session() as db:
        entity = await db.get(EntityRow, ident)
        ids = [alias.removeprefix("user:") for alias in await db.scalars(select(Alias.identifier).where(
            Alias.entity_id == ident, Alias.source == "telegram", Alias.identifier.startswith("user:")))]
    if entity is None or not ids:
        return None
    nick = (entity.attributes or {}).get("username")
    words = {form for key in name_keys(entity.name or "") for form in (key, *group_forms(key))}
    return (nick.lstrip("@").casefold() or None if isinstance(nick, str) else None, words,
            [rule.token for rule in await active_rules(ident)], ids)


def own_query(ids: list[str], named: set[str]) -> Select:
    """The sender expression is the one of ix_events_tg_sender_time (migration 046), else the whole table is read."""
    meta = Event.metadata_
    return select(Event.id).where(
        Event.source == "telegram", meta["sender_id"].as_string().in_(ids),
        Event.occurred_at >= utc_naive_now() - OWN_WINDOW,
        func.lower(meta["sender_username"].as_string()).in_(named)).limit(1)


async def _own_messages(ids: list[str], named: set[str]) -> bool:
    """Whether the owner himself has written under one of these names: another account or a former username."""
    async with get_session() as db:
        return await db.scalar(own_query(ids, named)) is not None


def _is_named(text: str, words: set[str], tokens: list[str]) -> bool:
    keys = [key for word in WORD.findall(text) for key in name_keys(word)]
    if any(same_word(form, key) or len(form) >= 3 and key.startswith(form) for form in words for key in keys):
        return True
    return any(re.search(rf"(?<!\w){re.escape(token)}(?!\w)", text, re.I) for token in tokens)


async def addressee(row: Row) -> str | None:
    """`_addressee`, where a slow or failed read is a doubt too and never fails the input."""
    try:
        async with asyncio.timeout(READ_S):
            return await _addressee(row)
    except (TimeoutError, SQLAlchemyError) as exc:
        log.warning("addressee unknown: %s", type(exc).__name__)
        return None


async def _replied_author(row: Row, ids: list[str]) -> str | None:
    """Who wrote the message this one replies to, OWNER or OTHER. None: the message is not stored or its author unknown.

    The replied message is found by its key in the same chat and account (`source_event_id`, the unique index)."""
    meta = row.get("meta") or {}
    number = meta.get("reply_to_msg_id")
    if type(number) is not int or number <= 0 or meta.get("external_reply"):
        return None
    async with get_session() as db:
        own = await db.get(Event, row["id"])
        if own is None or own.source != "telegram" or (own.source_event_id or "").count(":") < 2:
            return None
        key = f"{own.source_event_id.rsplit(':', 1)[0]}:{number}"
        parent = await db.scalar(select(Event).where(Event.source == "telegram", Event.source_event_id == key))
    said = (parent.metadata_ or {}) if parent else None
    if said is None:
        return None
    if (said.get("direction") in ("sent", "outgoing") or said.get("author_role") == "self" or said.get("from_me")
            or str(said.get("sender_id")) in ids):
        return OWNER
    return OTHER if said.get("sender_id") and said.get("author_role") == "counterparty" else None


async def _addressee(row: Row) -> str | None:
    """None when nobody is addressed by a username at the start or by a reply, or when the owner may be meant too.

    A reply to another member's message without the owner's name is addressed to that member. Being a member of
    the chat does not make the owner the addressee."""
    meta = row.get("meta") or {}
    if row.get("source") != "telegram" or meta.get("chat_kind") != "group" or meta.get("direction") != "received":
        return None
    text = _NOT_NAMES.sub(" ", parse_content(row.get("content")).body)
    address = _ADDRESS.match(text)
    replied = meta.get("reply_to_msg_id")
    if not (address or replied) or not (owner := await _owner()):
        return None
    nick, words, tokens, ids = owner
    to = {name.casefold() for name in USERNAME.findall(address["to"])} if address else set()
    if nick in to:
        return OWNER
    named = {name.casefold() for name in USERNAME.findall(text)}
    if named & _TAGS:
        return None
    if to and await _own_messages(ids, to):
        return OWNER
    # A reply to the owner, or to a message that is not stored, stays with the model as before.
    if replied and await _replied_author(row, ids) != OTHER:
        return None
    plain = re.sub(_NICK, " ", text)
    # A name close to his own may be his former one.
    if (not nick or not words or address and _MORE.match(address["rest"])
            or any(name.startswith(nick) or nick.startswith(name) for name in named)
            or _SHARED.search(plain) or _is_named(plain, words, tokens)
            or named != to and await _own_messages(ids, named - to) or await foreign_accounts(ids)):
        return None
    return OTHER


async def apply(result: Row, row: Row, *, waits: int = 0) -> Row:
    """A question to another member is not the owner's, a question to the owner is not closed silently.

    A request to the other member is his, even when the first triage sees a task, a question or a date in it.
    The decision of the model stays when the model is unsure, at importance from 70, with money or documents, a threat,
    or the owner's own words. Before the first triage these are unknown, so the input waits for it as a quiet doubt
    does (`waits`)."""
    audit = result.get("_dispatcher") or {}
    reaction = audit.get("reaction")
    if row.get("source") != "telegram" or row.get("owner_answer") or result.get("route") not in ("memory", "reply"):
        return result
    kept = {key: value for key, value in result.items() if key != "low_confidence"}
    if reaction in ASKS and not str(audit.get("by")).startswith("rule:") and not _owners_anyway(row):
        untriaged = row.get("status") in doubts.UNTRIAGED
        if (not untriaged and not _triaged(row) or untriaged and waits >= doubts.TRIAGE_WAITS
                or await addressee(row) != OTHER):
            return result
        if untriaged:
            return {**doubts.wait_triage(result), "triage_waits": waits + 1}
        return {**kept, "route": "memory", "own": False, "linked": None, "review": False, "question": None,
                "outcome": TO_OTHER, "_dispatcher": {**audit, "reaction": "no_action"}}
    if reaction == "no_action" and is_request(row) and await addressee(row) == OWNER:
        return {**kept, "review": True, "question": ASKED, "_dispatcher": {**audit, "reaction": "needs_owner"}}
    return result


def _owners_anyway(row: Row) -> bool:
    """Read by the owner whoever is addressed. A task, a question or a date of the triage say nothing about whose."""
    signals = (row.get("triage") or {}).get("signals") or []
    return bool((row.get("importance") or 0) >= 70 or row.get("nature") == "my_intent"
                or row.get("source") in _OWN_SOURCES or mark_read_gate.sensitive(row)
                or any(isinstance(signal, dict) and signal.get("type") in _ALARMS for signal in signals))


def _triaged(row: Row) -> bool:
    """The first triage is complete: it has said whether anybody has to act."""
    return row.get("status") == "done" and isinstance((row.get("triage") or {}).get("needs_action"), bool)
