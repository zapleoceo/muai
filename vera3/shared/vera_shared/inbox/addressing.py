"""Whom a message of a Telegram group is addressed to by @username: the owner, or somebody else."""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import Select, func, select
from sqlalchemy.exc import SQLAlchemyError

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow as Event
from vera_shared.db.models_graph import EntityAliasRow as Alias
from vera_shared.db.models_graph import EntityRow
from vera_shared.inbox import doubts
from vera_shared.inbox.contracts import Row
from vera_shared.inbox.triage_safety import is_request, sensitive
from vera_shared.ingest.envelope import parse_content
from vera_shared.links.context_data import owner_entity_id
from vera_shared.links.matcher_text import USERNAME, WORD, name_keys, same_word
from vera_shared.links.name_forms import group_forms
from vera_shared.links.nicknames import active_rules
from vera_shared.telegram_accounts import foreign_accounts
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
READ_S = 2.0
OWNER, OTHER = "owner", "other"
OWN_WINDOW = timedelta(days=365)
ASKS = ("needs_owner", "reply_needed")
ASKED = "В группе обращаются к владельцу по нику. Нужен ли ответ?"
TO_OTHER = "обращение к другому"
DETACHED = "ответ на сообщение из другого чата без участия владельца"
_NOT_NAMES = re.compile(r"https?://\S+|www\.\S+|\S+@\S+\.\S+|\b[\w-]+(?:\.[\w-]+)+/\S*", re.I)
_NICK = r"@[A-Za-z0-9_]{4,32}(?!\w)"
_AND = r"(?:и|та|і|and|&|\+)"
# The address opens the message: one or several usernames in a row.
_ADDRESS = re.compile(rf"\W*?(?P<to>{_NICK}(?:(?:\s*,\s*|\s+)(?:{_AND}\s+)?{_NICK})*)(?P<rest>.*)", re.I | re.S)
# "and" adds somebody without a username, a dash tells about the account.
_MORE = re.compile(rf"\s*,?\s*(?:{_AND}\s|[-–—])", re.I)
# The usernames are the address only when they are called: a comma or a colon right after them. "@x деньги перевёл,
# проверишь?" tells about @x. After the sign "который…" or an opening quote is a story about the person, not a call.
_EXPLICIT = re.compile(r"[,:](?!\s*(?:котор|[«\"“„‘']))", re.I)
# Money, a term or access in a reply to another member without his username: the question stays with the owner.
# The shared sensitivity check does not know these words. Match words/time expressions, not
# arbitrary mentions of a day or the preposition "к" ("подойди к столу").
_RU_DAY = (r"завтра|послезавтра|понедельник\w*|вторник\w*|сред[аеуы]|четверг\w*|пятниц\w*"
           r"|суббот\w*|воскресень\w*|вечер\w*|утр[ауо]|обед\w*")
_EN_DAY = r"today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|tonight|noon|midnight|morning|evening"
_CLOCK = r"\d{1,2}:\d{2}"
_DATE = r"\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?"
_MONTH = r"января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря"
_KEEPS = re.compile(
    r"\b(?:перевед\w*|перевёл\w*|перевод\w*|перевест\w*|скинь\w*|оплат\w*|заплат\w*|верни(?:те)?"
    r"|кинь(?:те)?|деньг\w*|денег|тысяч\w*|тыс|млн|бакс\w*|доллар\w*|донг\w*|рубл\w*|pay|money)\b"
    r"|\b(?:на\s+карту|за\s+сч[её]т)\b|\bsend\s+me\s+[$€₽₫]?\s*\d+"
    r"|(?<!\w)\d+(?:[.,]\d+)?\s*(?:[кk]|тыс|млн)(?!\w)"
    r"|\b(?:доступ\w*|логин\w*|парол\w*|ключ\s+от|access|login|password|срок\w*|дедлайн\w*|deadline)\b"
    rf"|\b(?:до|к)\s+(?:{_RU_DAY}|{_CLOCK}|{_DATE}|\d{{1,2}}\s+(?:{_MONTH}))(?!\w)"
    rf"|\b(?:by|until)\s+(?:{_EN_DAY}|{_CLOCK}|{_DATE}|\d{{1,2}}\s*(?:am|pm))(?!\w)", re.I)
# A Telegram bot's username ends in "bot"; a channel is not a person either.
_MACHINES = ("bot", "channel", "chan", "news")
# A tag of the whole group and words about several people or about the owner without a name.
_TAGS = frozenset({"everyone", "everybody", "channel", "here", "group", "chat", "team", "online", "admin", "admins"})
_SHARED = re.compile(r"\b(?:все|всем|всех|всеми|всі|всім|усі|усім|остальн\w*|решта|ребят\w*|коллег\w*|народ|хозя\w+|шеф\w*|босс?\w{0,2}"
                     r"|начальник\w*|everyone|everybody|all|guys|team|boss|owner)\b", re.I)
# What the owner reads himself, whoever is addressed: a threat, the owner's own words, a command to Vera.
_ALARMS = frozenset({"anomaly", "security_alert"})
_OWN_SOURCES = frozenset({"voice_command", "manual", "vera_chat"})


@dataclass(frozen=True)
class _Owner:
    ident: int
    nick: str | None
    words: set[str]
    tokens: list[str]
    ids: list[str]


async def _owner() -> _Owner | None:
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
    return _Owner(ident, nick.lstrip("@").casefold() or None if isinstance(nick, str) else None, words,
                  [rule.token for rule in await active_rules(ident)], ids)


def _person(entity: EntityRow, owner: _Owner, aliases: list[str]) -> bool:
    """A person of the graph with a Telegram account that is not the owner's. A bot, a channel or a group is not."""
    accounts = [alias.removeprefix("user:") for alias in aliases if alias.startswith("user:")]
    return (entity.id != owner.ident and entity.type == "person" and (entity.attributes or {}).get("is_bot") is not True
            and bool(accounts) and not set(accounts) & set(owner.ids)
            and not any(alias == f"chat:{account}" for account in accounts for alias in aliases))


async def _aliases(db, idents: set[int]) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {ident: [] for ident in idents}
    for ident, alias in await db.execute(select(Alias.entity_id, Alias.identifier).where(
            Alias.entity_id.in_(idents), Alias.source == "telegram")):
        found[ident].append(alias)
    return found


async def _other_people(names: set[str], owner: _Owner) -> bool:
    """Each username is another person known to the graph. A username nobody knows may be the owner's second one."""
    if not names or any(name.endswith(_MACHINES) for name in names):
        return False
    key = func.lower(EntityRow.attributes["username"].as_string())
    async with get_session() as db:
        entities = list(await db.scalars(select(EntityRow).where(key.in_(names))))
        aliases = await _aliases(db, {entity.id for entity in entities})
    by_name: dict[str, list[EntityRow]] = {}
    for entity in entities:
        by_name.setdefault(str((entity.attributes or {}).get("username")).lstrip("@").casefold(), []).append(entity)
    # Every entity under the name must be another person: a channel or the owner with the same name is a doubt.
    return all(by_name.get(name) and all(_person(entity, owner, aliases[entity.id]) for entity in by_name[name])
               for name in names)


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
    return (await addressed(row))[0]


async def addressed(row: Row) -> tuple[str | None, bool]:
    """`addressee` and whether the other member is called by his username (not only by a reply)."""
    try:
        async with asyncio.timeout(READ_S):
            return await _addressee(row)
    except (TimeoutError, SQLAlchemyError) as exc:
        log.warning("addressee unknown: %s", type(exc).__name__)
        return None, False


async def _replied_author(row: Row, owner: _Owner) -> str | None:
    """Who wrote the message this one replies to, OWNER or OTHER. None: the message is not stored or its author unknown.

    The replied message is found by its key in the same chat and account (`source_event_id`, the unique index).
    OTHER only for a person of the graph: a message of a group, a channel or a bot has no known author, and the owner
    himself writes so on behalf of a group or a channel."""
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
        sender = str(said.get("sender_id") or "")
        if (said.get("direction") in ("sent", "outgoing") or said.get("author_role") == "self" or said.get("from_me")
                or sender in owner.ids):
            return OWNER
        if (not sender or said.get("author_role") != "counterparty" or said.get("is_bot")
                or str(said.get("sender_username") or "").casefold().endswith(_MACHINES)):
            return None
        idents = set(await db.scalars(select(Alias.entity_id).where(
            Alias.source == "telegram", Alias.identifier.in_((f"user:{sender}", f"chat:{sender}")))))
        entities = list(await db.scalars(select(EntityRow).where(EntityRow.id.in_(idents))))
        aliases = await _aliases(db, idents)
    people = bool(entities) and all(_person(entity, owner, aliases[entity.id]) for entity in entities)
    return OTHER if people else None


async def _addressee(row: Row) -> tuple[str | None, bool]:
    """None when nobody is addressed by a username at the start or by a reply, or when the owner may be meant too.

    The usernames at the start are the address only when they are called (`_EXPLICIT`) and each is another person
    known to the graph (`_other_people`). A reply to another member's message without the owner's name is addressed
    to that member (`_replied_author`). Being a member of the chat does not make the owner the addressee."""
    meta = row.get("meta") or {}
    if row.get("source") != "telegram" or meta.get("chat_kind") != "group" or meta.get("direction") != "received":
        return None, False
    text = _NOT_NAMES.sub(" ", parse_content(row.get("content")).body)
    address = _ADDRESS.match(text)
    replied = meta.get("reply_to_msg_id")
    if not (address or replied) or not (owner := await _owner()):
        return None, False
    nick, ids = owner.nick, owner.ids
    to = {name.casefold() for name in USERNAME.findall(address["to"])} if address else set()
    if nick in to:
        return OWNER, False
    named = {name.casefold() for name in USERNAME.findall(text)}
    if named & _TAGS:
        return None, False
    if to and await _own_messages(ids, to):
        return OWNER, False
    # A username told about ("@x сказал…"), a bot, a channel or a username nobody knows: as before.
    if address and (_MORE.match(address["rest"]) or not _EXPLICIT.match(address["rest"])
                    or not await _other_people(to, owner)):
        return None, False
    # A reply to the owner, to a group, a channel or a bot, or to a message that is not stored: as before.
    if replied and await _replied_author(row, owner) != OTHER:
        return None, False
    plain = re.sub(_NICK, " ", text)
    # A name close to his own may be his former one.
    if (not nick or not owner.words
            or any(name.startswith(nick) or nick.startswith(name) for name in named)
            or _SHARED.search(plain) or _is_named(plain, owner.words, owner.tokens)
            or named != to and await _own_messages(ids, named - to) or await foreign_accounts(ids)):
        return None, False
    return OTHER, bool(address)


def _detached(meta: Row) -> bool:
    """A reply to another chat, where the owner never wrote: its original is not stored and cannot be checked."""
    return (meta.get("external_reply") is True and meta.get("owner_participates") is False
            and meta.get("chat_kind") in ("group", "channel") and meta.get("direction") == "received")


async def _calls_nobody_here(row: Row) -> bool:
    """The words do not reach the owner: no name, tag, unknown username, money, term or access. A doubt is False."""
    if sensitive(row) or _keeps(row):
        return False
    text = _NOT_NAMES.sub(" ", parse_content(row.get("content")).body)
    named = {name.casefold() for name in USERNAME.findall(text)}
    plain = re.sub(_NICK, " ", text)
    try:
        async with asyncio.timeout(READ_S):
            owner = await _owner()
            if (not owner or not owner.nick or not owner.words or owner.nick in named or named & _TAGS
                    or _SHARED.search(plain) or _is_named(plain, owner.words, owner.tokens)):
                return False
            return not (named and not await _other_people(named, owner) or await foreign_accounts(owner.ids))
    except (TimeoutError, SQLAlchemyError) as exc:
        log.warning("addressee unknown: %s", type(exc).__name__)
        return False


async def apply(result: Row, row: Row, *, waits: int = 0) -> Row:
    """A question to another member is not the owner's, a question to the owner is not closed silently.

    A request to the other member is his, even when the first triage sees a task, a question or a date in it.
    The decision of the model stays when the model is unsure, at importance from 70, a threat, or the owner's own
    words. Money, terms or access close the question only when another known person is called by his username: a
    reply alone leaves it. Before the first triage these are unknown, so the input waits for it as a quiet doubt
    does (`waits`).

    An external reply in a chat without the owner (`_detached`), with no action seen by the first triage and no call
    to him, is only remembered: there is no original to check."""
    audit = result.get("_dispatcher") or {}
    reaction = audit.get("reaction")
    if row.get("source") != "telegram" or row.get("owner_answer") or result.get("route") not in ("memory", "reply"):
        return result
    kept = {key: value for key, value in result.items() if key != "low_confidence"}
    if reaction in ASKS and not str(audit.get("by")).startswith("rule:") and not _owners_anyway(row):
        untriaged = row.get("status") in doubts.UNTRIAGED
        if not untriaged and not _triaged(row) or untriaged and waits >= doubts.TRIAGE_WAITS:
            return result
        if _detached(row.get("meta") or {}):
            acts = not untriaged and (row.get("triage") or {}).get("needs_action") is not False
            if audit.get("urgent") or acts or not await _calls_nobody_here(row):
                return result
            outcome = DETACHED
        else:
            to, by_name = await addressed(row)
            if to != OTHER or not by_name and (sensitive(row) or _keeps(row)):
                return result
            outcome = TO_OTHER
        if untriaged:
            return {**doubts.wait_triage(result), "triage_waits": waits + 1}
        return {**kept, "route": "memory", "own": False, "linked": None, "review": False, "question": None,
                "outcome": outcome, "_dispatcher": {**audit, "reaction": "no_action"}}
    if reaction == "no_action" and is_request(row) and await addressee(row) == OWNER:
        return {**kept, "review": True, "question": ASKED, "_dispatcher": {**audit, "reaction": "needs_owner"}}
    return result


def _keeps(row: Row) -> bool:
    return bool(_KEEPS.search(parse_content(row.get("content")).body))


def _owners_anyway(row: Row) -> bool:
    """Read by the owner whoever is addressed. A task, a question or a date of the triage say nothing about whose.

    Money, terms and access are not here: `apply` keeps them unless another known person is called by name."""
    signals = (row.get("triage") or {}).get("signals") or []
    return bool((row.get("importance") or 0) >= 70 or row.get("nature") == "my_intent"
                or row.get("source") in _OWN_SOURCES
                or any(isinstance(signal, dict) and signal.get("type") in _ALARMS for signal in signals))


def _triaged(row: Row) -> bool:
    """The first triage is complete: it has said whether anybody has to act."""
    return row.get("status") == "done" and isinstance((row.get("triage") or {}).get("needs_action"), bool)
