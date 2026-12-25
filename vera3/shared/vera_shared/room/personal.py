"""The «личное» mark of a card and who works with it. No database here: the models import this module."""
from __future__ import annotations

from typing import Any

# The names under "Личные дела" and "Семья" in the project catalog of the console. A test keeps them equal.
# The list only gives new items their mark. After that every check reads the mark, see is_personal.
PRIVATE_PROJECTS = frozenset({
    "personal", "личные дела", "личное", "личные проекты", "личные интеграции", "устройства",
    "personal-travel", "dot-pc", "family", "семья"})

#: Session names that carry rights, lower case. Their registration never expires, so nobody else takes the name.
PERMANENT_NAMES = frozenset({"dot", "claude-duet", "claude duet", "duet", "owner", "dima"})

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


def private_recipient(principal: str, session: str | None) -> bool:
    """The owner's division of work: Duet and DOT handle personal notices. A grant neither adds nor blocks."""
    return principal == "claude-duet" or session == "DOT" and principal in {"codex", "dot"}


def is_personal(task: Any) -> bool:
    """The mark of a card. A card written without one, by code older than migration 124, follows its project."""
    mark = getattr(task, "personal", None)
    return private_project(task.project) if mark is None else mark
