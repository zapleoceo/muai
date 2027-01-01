"""The one table of instructions: every rule is stored once, under the pair "kind + identifier".

`collect` turns the facts of a task into keys and reads their rules. A new kind of key is one more
entry in `KINDS`: rules with a title reach every caller through `titled`, no caller changes.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND
from vera_shared.projects.rules import chat_key

AGENT_RULES_KIND = "inbox_agent_rules"
CHAT_RULES_KIND = "inbox_chat_rules"
STAFF_KIND = "policy"
COMMON_KIND = "inbox"

#: What is known about the task: `project`, `agent` (canonical keys) and `event` (`source` and `meta` of the message).
Facts = Mapping[str, Any]


def telegram_chat(event: Mapping[str, Any]) -> str | None:
    """The key of a Telegram chat, the same as in project_membership. ValueError or TypeError when the id is broken."""
    chat = (event.get("meta") or {}).get("chat_id")
    return str(chat_key(chat)) if event.get("source") == "telegram" and chat else None


def _named(fact: str) -> Callable[[Facts], Iterable[str]]:
    return lambda facts: filter(None, [facts.get(fact)])


def _chat(facts: Facts) -> Iterable[str]:
    try:
        return filter(None, [telegram_chat(facts.get("event") or {})])
    except (ValueError, TypeError):
        return ()


@dataclass(frozen=True)
class Kind:
    name: str
    ids: Callable[[Facts], Iterable[str]]
    #: heading in the request; without one the caller places the text itself
    title: str = ""
    field: str = "text"


KINDS: tuple[Kind, ...] = (
    Kind(PROJECT_RULES_KIND, _named("project")),
    Kind(COMMON_KIND, lambda facts: ("rules",) if facts.get("agent") == "dispatcher" else ()),
    Kind(STAFF_KIND, _named("agent"), field="rules"),
    Kind(AGENT_RULES_KIND, _named("agent")),
    Kind(CHAT_RULES_KIND, _chat, title="Памятка чата, из которого пришло сообщение"),
)


@dataclass(frozen=True)
class Rule:
    kind: str
    ident: str
    text: str
    title: str = ""


def keys(facts: Facts) -> tuple[tuple[Kind, str], ...]:
    """Which entries of the table concern this task. Tasks with equal keys get the same rules."""
    return tuple((kind, ident) for kind in KINDS for ident in kind.ids(facts))


async def collect(facts: Facts, session: AsyncSession | None = None) -> list[Rule]:
    """The saved rules of this task in the order of `KINDS`. Without keys the database is not read."""
    wanted = keys(facts)
    if not wanted:
        return []
    if session is None:
        async with get_session() as db:
            return await collect(facts, db)
    rows = await session.execute(select(Doc.kind, Doc.id, Doc.body).where(
        tuple_(Doc.kind, Doc.id).in_([(kind.name, ident) for kind, ident in wanted])))
    bodies = {(name, ident): body or {} for name, ident, body in rows}
    rules = [Rule(kind.name, ident, (bodies.get((kind.name, ident), {}).get(kind.field) or "").strip(), kind.title)
             for kind, ident in wanted]
    return [rule for rule in rules if rule.text]


def titled(rules: Iterable[Rule]) -> str:
    """The rules that carry their own heading, as one block of the request."""
    return "\n\n".join(f"{rule.title}:\n{rule.text}" for rule in rules if rule.title)
