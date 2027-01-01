"""Project identification and the two rule documents used before acting on an event."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Any, Literal

from sqlalchemy import select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow, ProjectMembershipRow
from vera_shared.db.models_console import ConsolePrefRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.inbox.instructions import (
    AGENT_RULES_KIND,
    COMMON_KIND,
    STAFF_KIND,
    collect,
    telegram_chat,
    titled,
)
from vera_shared.inbox.project_prompts import default_project_prompt
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND, inbox_project_key, same_project
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.projects.rules import BEER_AI, PROJECTS
from vera_shared.projects.source_identity import is_sepay_sender, is_veranda_mail
from vera_shared.projects.telegram_binding import OWNER_SOURCE, primary_group

EVENT_KIND = "inbox_project_answer"
SOURCE_KIND = "inbox_project_source"
KNOWN = (set(PROJECTS) - {"other"}) | {"vera", "office", "sim", "aibroker", "sniffer", "sinos"}
DEFAULT_AGENT = "Действуй только в пределах своей роли. Если решение неоднозначно, уточни его у владельца."
BOTH = ("Обязательны оба уровня правил. Запрет любого уровня имеет приоритет. "
        "При противоречии не выполняй действие, задай вопрос владельцу.")
QUESTION = "К какому проекту отнести сообщение? Назовите проект разово или напишите «Всегда проект: …»."
ALIASES = {"личное": "personal", "семья": "family", "офис": "office", "новости": "news",
           "веранда": "veranda", "вера": "vera", "ит степ": "itstep", "it step": "itstep", "muai": "vera"}
URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
NAMES = re.compile(r"(?<!\w)(?:it[ -]?step|ит степ|vera|веранда|veranda|muai|office|aibroker|sim|sniffer|sinos)(?!\w)", re.I)

_SOURCE_SCOPE = re.compile(
    r"^(?:это и )?все (?:сообщения|публикации) (?:этой|той) группы\s*[-–—:]\s*|"
    r"^все (?:сообщения|публикации) (?:этого|того) канала\s*[-–—:]\s*",
)
_READ_ONLY = re.compile(
    r"(?:в память|(?:просто|только) (?:читать|читай) и "
    r"(?:(?:важные )?факты (?:записывать|сохранять)|"
    r"(?:записывай|записывать|сохраняй|сохранять) (?:важные )?факты))"
)
_READ_CONTEXT = re.compile(
    r"(?:это (?:публичная|открытая) группа|это (?:публичный|открытый) канал)"
    r"(?:,\s*(?:и\s+)?(?:пересмотри|перепроверь) (?:все\s+)?"
    r"(?:(?:следующие|похожие|остальные)\s+)?вопросы (?:про эту группу|по этой группе|по этому каналу))?"
)


def memory_answer_scope(text: str) -> Literal["event", "channel"] | None:
    """Recognize an explicit read-only choice with no conflicting instruction."""
    parts = [" ".join(part.split()) for part in re.split(r"[.!?;]", text.casefold()) if part.strip()]
    if not parts or not all(_READ_CONTEXT.fullmatch(part) for part in parts[1:]):
        return None
    scoped = _SOURCE_SCOPE.match(parts[0])
    choice = parts[0][scoped.end():] if scoped else parts[0]
    if _READ_ONLY.fullmatch(choice):
        return "channel" if scoped else "event"
    return None


def confidence_threshold() -> float:
    value = flags.number("DISPATCHER_MIN_CONFIDENCE")
    return value if 0 < value <= 1 else 0.7


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    project: str | None
    agent: str | None
    project_rules: str
    agent_rules: str
    #: rules of narrower keys, such as the memo of the chat, with their own headings
    extra: str = ""

    @property
    def allowed(self) -> bool:
        return bool(self.project and self.agent and self.project_rules and self.agent_rules)

    @property
    def prompt(self) -> str:
        if not self.allowed:
            return "Уточни проект и исполнителя до любого действия."
        return (f"{BOTH}\nПравила проекта {self.project}{same_project(self.project or "")}:\n{self.project_rules}\n"
                f"Правила агента {self.agent}:\n{self.agent_rules}" + (f"\n{self.extra}" if self.extra else ""))

    @property
    def receipt(self) -> dict[str, str | None]:
        # Without narrower rules the receipt keeps its earlier form, so saved decisions stay valid.
        return {"project": self.project, "agent": self.agent,
                "project_version": _digest(self.project_rules)[:16], "agent_version": _digest(self.agent_rules)[:16],
                **({"extra_version": _digest(self.extra)[:16]} if self.extra else {})}


async def load_policy(project: str | None, agent: str, session: AsyncSession | None = None, *,
                      event: Mapping[str, Any] | None = None) -> Policy:
    """`event` is the message being handled (`source`, `meta`): only it brings the memo of its chat."""
    key = inbox_project_key(project)
    role = project_key_or_none(agent)
    if not key or not role or key in {"unknown", "none", "unclassified"}:
        return Policy(None, role, "", "")
    if session is None:
        async with get_session() as db:
            return await load_policy(key, role, db, event=event)
    found = await collect({"project": key, "agent": role, "event": event}, session)
    texts = {rule.kind: rule.text for rule in found if not rule.title}
    common = ""
    if role == "dispatcher":
        common = texts.get(COMMON_KIND, "")
        if not common:
            pref = await session.get(ConsolePrefRow, "dispatcher.rules")
            value = pref.value if pref else None
            text = value.get("text") if isinstance(value, dict) else value
            common = (text.strip() if isinstance(text, str) else "") or flags.text("INBOX_OWNER_RULES").strip()
        common = common[:4000]
    rules = texts.get(PROJECT_RULES_KIND) or default_project_prompt(key)
    fallback = DEFAULT_AGENT
    if key not in {"sim", "veranda"}:
        fallback = ("Действуй в пределах полномочий. При неопределённости проверь доступные источники "
                    "и правила проекта. Передай вопрос профильному исполнителю по маршруту своей роли. "
                    "У владельца уточняй только решение, которое зависит от него.")
    agent_rules = (common, texts.get(STAFF_KIND), texts.get(AGENT_RULES_KIND) or fallback)
    return Policy(key, role, rules, "\n".join(filter(None, agent_rules)), titled(found))


@dataclass(frozen=True)
class ProjectChoice:
    project: str | None
    reason: str
    question: str | None
    evidence: list[str]


def source_identity(source: str, account: str, meta: dict[str, Any]) -> str | None:
    # Never learn the whole mailbox from one correspondent. No raw identities in the journal.
    chat = meta.get("chat_id")
    if source in {"telegram", "whatsapp", "zalo"} and chat:
        identity = str(chat)
    elif source == "gmail" and isinstance(meta.get("from"), str):
        identity = parseaddr(meta["from"])[1].strip().casefold()
        if "@" not in identity or identity == account.casefold():
            return None
    else:
        return None
    return _digest("\0".join((source, account.casefold(), identity)))


def _key(name: str) -> str | None:
    return inbox_project_key(ALIASES.get(name.strip().casefold(), name))


def _refs(row: dict[str, Any]) -> list[tuple[str, str]]:
    identity = source_identity(row.get("source") or "", row.get("account") or "", row.get("meta") or {})
    return [(EVENT_KIND, str(row.get("id"))), *([(SOURCE_KIND, identity)] if identity else [])]


async def _bindings(rows: list[dict[str, Any]],
                    session: AsyncSession) -> tuple[dict[str, list[str]], dict[tuple[str, str], dict[str, Any]]]:
    """Confirmed projects of these chats and the owner's answers, in two queries for any number of rows."""
    chats: set[str] = set()
    for row in rows:
        try:
            chats.add(telegram_chat(row) or "")
        except (ValueError, TypeError):
            continue
    members: dict[str, list[str]] = {}
    if chats := chats - {""}:
        membership = ProjectMembershipRow
        for key, project, source in await session.execute(
                select(membership.key, membership.project, membership.source).where(
                    membership.kind == "chat", membership.key.in_(sorted(chats)))):
            if project != BEER_AI or source == OWNER_SOURCE:
                members.setdefault(key, []).append(project)
    refs = sorted({ref for row in rows for ref in _refs(row)})
    docs = await session.execute(select(Doc.kind, Doc.id, Doc.body).where(tuple_(Doc.kind, Doc.id).in_(refs)))
    return members, {(kind, ident): body for kind, ident, body in docs}


def _verified(row: dict[str, Any], members: dict[str, list[str]],
              docs: dict[tuple[str, str], dict[str, Any]]) -> ProjectChoice | None:
    """The project by trusted signs only. None: there are none, and the text may only hint at one."""
    meta, source, account = row.get("meta") or {}, row.get("source") or "", row.get("account") or ""
    verified: dict[str, str] = {}
    if is_veranda_mail(source, account, meta) or is_sepay_sender(source, meta):
        verified["connector"] = "veranda"
    try:
        chat = telegram_chat(row)
    except (ValueError, TypeError):
        return ProjectChoice(None, "invalid_chat", QUESTION, [])
    for name in sorted(members.get(chat or "", ())):
        if name == BEER_AI and primary_group(account, meta) != chat:
            continue
        if key := _key(name):
            verified["chat:" + key] = key
    if source == "gmail" and account.casefold().endswith("@itstep.org"):
        verified["account"] = "itstep"
    for ref in _refs(row):
        if (key := _key(docs.get(ref, {}).get("project", ""))) and key != BEER_AI:
            verified[ref[0]] = key
            break
    if not verified:
        return None
    if len(set(verified.values())) != 1:
        return ProjectChoice(None, "project_conflict", QUESTION, sorted(verified))
    return ProjectChoice(next(iter(verified.values())), "verified", None, sorted(verified))


async def verified_choices(rows: list[dict[str, Any]], session: AsyncSession) -> dict[int, ProjectChoice]:
    """Trusted project evidence, including conflicts that forbid an inferred choice."""
    if not rows:
        return {}
    members, docs = await _bindings(rows, session)
    return {row["id"]: choice for row in rows if (choice := _verified(row, members, docs))}


async def verified_projects(rows: list[dict[str, Any]], session: AsyncSession) -> dict[int, ProjectChoice]:
    """Same trusted signs as `resolve_project`, for a page of events."""
    return {ident: choice for ident, choice in (await verified_choices(rows, session)).items()
            if choice.reason == "verified"}


async def configured_project_keys(session: AsyncSession) -> frozenset[str]:
    """The same canonical vocabulary as owner binding, plus explicitly configured project rules.

    A suggested key is routing evidence, not an owner rule or access grant.
    """
    configured = await session.scalars(select(Doc.id).where(Doc.kind == PROJECT_RULES_KIND))
    return frozenset(KNOWN | {key for name in configured if (key := _key(name))})


async def resolve_project(row: dict[str, Any], session: AsyncSession | None = None) -> ProjectChoice:
    if session is None:
        async with get_session() as db:
            return await resolve_project(row, db)
    if choice := _verified(row, *await _bindings([row], session)):
        return choice
    meta = row.get("meta") or {}
    hints: dict[str, str] = {}
    key = _key(row.get("project") or "")
    if key and key != BEER_AI and (key in KNOWN or await session.get(Doc, (PROJECT_RULES_KIND, key))):
        hints["event"] = key
    for field, value in (("subject", meta.get("subject")), ("chat_title", meta.get("chat_title")),
                         ("content", row.get("content"))):
        visible_text = URL.sub(" ", str(value or "")[:4000])
        for match in NAMES.finditer(visible_text):
            if key := _key(match.group()):
                hints[field + ":" + key] = key
    if len(set(hints.values())) != 1:
        return ProjectChoice(None, "project_conflict" if hints else "unknown_project", QUESTION, sorted(hints))
    return ProjectChoice(next(iter(hints.values())), "matched", None, sorted(hints))


def named_project(text: str) -> tuple[str | None, bool]:
    """The project when the whole answer is its name, and whether the owner asked to remember it."""
    answer = text.strip().casefold().rstrip(".!")
    persistent = re.match(r"^(?:всегда|запомни|на будущее)\b[\s,:-]*", answer)
    if persistent:
        answer = answer[persistent.end():]
    name = re.sub(r"^(?:(?:разово|только сейчас|это)\b[\s,:-]*)?(?:(?:в )?проект\b[\s,:-]*)?", "", answer)
    return _key(name), bool(persistent)


async def record_answer(db: AsyncSession, event_id: int, project: str | None, text: str,
                        question: str) -> str | None:
    """Called only from an authenticated owner reply, in the same transaction."""
    del question  # The owner’s answer determines the project. Never infer it from the question.
    key, persistent = named_project(text)
    channel_reading = memory_answer_scope(text) == "channel"
    if not channel_reading and (not key or (key not in KNOWN and not await db.get(Doc, (PROJECT_RULES_KIND, key)))):
        return None
    event = await db.get(EventRow, event_id)
    if event is None:
        return None
    meta = event.metadata_ or {}
    identity = source_identity(event.source, event.account or "", meta)
    if channel_reading:
        if (event.source != "telegram" or meta.get("is_channel") is not True
                or meta.get("is_group") is not False or not identity):
            return None
        choice = await resolve_project({"id": event_id, "project": event.project, "source": event.source,
                                        "account": event.account, "meta": meta}, session=db)
        if choice.project in {"itstep", "sinos"} or choice.reason in {"project_conflict", "invalid_chat"}:
            return None
        # The confirmed source rule is scoped to this channel and Telegram account.
        key, persistent = "news", True
    docs = [(EVENT_KIND, str(event_id))]
    if persistent and identity:
        docs.append((SOURCE_KIND, identity))
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    for kind, ident in docs:
        body = {"project": key, "event_id": event_id}
        stmt = insert(Doc).values(kind=kind, id=ident, body=body)
        await db.execute(stmt.on_conflict_do_update(index_elements=[Doc.kind, Doc.id], set_={"body": body}))
    return key
