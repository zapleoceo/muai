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

#: Records written before the hub passed its agent's own name carry `hub/<agent>`. They read as `<agent>`.
HUB_PREFIX = "hub/"


def plain_agent(name: str | None) -> str:
    """An agent's one name: `hub/X` from older records is X. Other names stay as they are."""
    return (name or "").removeprefix(HUB_PREFIX)


def agent_aliases(agent: str) -> tuple[str, str]:
    """The names one agent's records may carry: X and the older `hub/X`, for queries by recipient or author."""
    plain = plain_agent(agent)
    return plain, HUB_PREFIX + plain


def same_agent(left: str | None, right: str | None) -> bool:
    """Both names belong to one agent, counting an older `hub/X` as X. Empty names belong to nobody."""
    return bool(left and right) and plain_agent(left) == plain_agent(right)


def private_project(project: str | None) -> bool:
    return (project or "").strip().casefold() in PRIVATE_PROJECTS


def private_recipient(principal: str, session: str | None) -> bool:
    """The owner's division of work: Duet and DOT handle personal notices. A grant neither adds nor blocks."""
    principal = plain_agent(principal)
    return principal == "claude-duet" or session == "DOT" and principal in {"codex", "dot"}


def is_personal(task: Any) -> bool:
    """The mark of a card. A card written without one, by code older than migration 124, follows its project."""
    mark = getattr(task, "personal", None)
    return private_project(task.project) if mark is None else mark
