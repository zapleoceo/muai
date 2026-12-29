"""The «личное» mark of a card and who works with it. No database here: the models import this module."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# The names under "Личные дела" and "Семья" in the project catalog of the console. A test keeps them equal.
# The list only gives new items their mark. After that every check reads the mark, see is_personal.
PRIVATE_PROJECTS = frozenset({
    "personal", "личные дела", "личное", "личные проекты", "личные интеграции", "устройства",
    "personal-travel", "dot-pc", "family", "семья"})

#: Session names that carry rights, lower case. Their registration never expires, so nobody else takes the name.
PERMANENT_NAMES = frozenset({"dot", "claude-duet", "claude duet", "duet", "owner", "dima"})

#: DOT works under these accounts, and so do developers: only the session name tells them apart.
DOT = "DOT"
DOT_ACCOUNTS = frozenset({"codex", "dot"})
#: Sessions the owner added in the Pult, a copy kept by office.personal_keepers. Empty until it is read.
_added: frozenset[str] = frozenset()

#: The hub used to sign its agents `hub/<agent>`. Migration 145 renamed the Room records; settings may still carry it.
HUB_PREFIX = "hub/"


def plain_agent(name: str | None) -> str:
    """An agent's one name: `hub/X` from an older setting is X. Other names stay as they are."""
    return (name or "").removeprefix(HUB_PREFIX)


def addressee(name: str | None) -> str | None:
    """A recipient as the Room stores it: a letter to `hub/X` goes to X, else nobody would ever read it."""
    return plain_agent(name) or name


def private_project(project: str | None) -> bool:
    return (project or "").strip().casefold() in PRIVATE_PROJECTS


def add_sessions(names: Iterable[str]) -> None:
    """Replace the copy of the owner's list."""
    global _added
    _added = frozenset(names)


def added_sessions() -> frozenset[str]:
    return _added


def rights_names() -> frozenset[str]:
    """Names, in lower case, that only the owner may free or hand over."""
    return PERMANENT_NAMES | {name.casefold() for name in _added}


def private_recipient(principal: str, session: str | None) -> bool:
    """The owner's division of work: Duet, DOT and the sessions of DOT that the owner added handle personal notices.
    A grant neither adds nor blocks."""
    return principal == "claude-duet" or principal in DOT_ACCOUNTS and (session == DOT or session in _added)


def is_personal(task: Any) -> bool:
    """The mark of a card. A card written without one, by code older than migration 124, follows its project."""
    mark = getattr(task, "personal", None)
    return private_project(task.project) if mark is None else mark
