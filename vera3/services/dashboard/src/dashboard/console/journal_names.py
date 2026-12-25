"""Names of agents and cards in the owner's journals. The screens show them and the search looks for them."""
from __future__ import annotations

from sqlalchemy import ColumnElement, case, func, literal, or_
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.redact_view import redact_view

from dashboard.console.areas import PERSONAL, AreaRules, area_of

# NAMES in static/js/ui.js repeats a part of this: other screens draw it without a server name. A test compares them.
AGENT_NAMES = {
    "claude": "Claude", "claude-duet": "Duet", "dot": "Dot", "codex": "Codex", "vera": "Вера", "owner": "Дима",
    "dispatcher": "Диспетчер", "watchdog": "Сторож", "janitor": "Сторож карточек", "system": "Система", "office_dashboard": "Пульт",
    "office-qa": "ОТК", "broker-claude": "Claude (брокер)", "broker-codex": "Codex (брокер)",
}
_INBOX = "vera-inbox-"
_INBOX_NAME = "Входящее "


def agent_name(agent: str | None) -> str | None:
    return AGENT_NAMES.get(agent, agent) if agent else None


def agents_named(text: str) -> list[str]:
    return [agent for agent, name in AGENT_NAMES.items() if text.casefold() in name.casefold()]


def card_title(task: RoomTaskRow, rules: AreaRules) -> str | None:
    """Work cards stay without text, as on the desktop."""
    if area_of(task, rules) != PERSONAL:
        return None
    if task.title:
        return redact_view(task.title)
    return _INBOX_NAME + task.task_id.removeprefix(_INBOX) if task.task_id.startswith(_INBOX) else None


def card_matches(text: str) -> ColumnElement[bool]:
    """SQL condition: the shown name or the id of a card has the text."""
    card = RoomTaskRow
    untitled = func.coalesce(card.title, "") == ""
    shown = case((untitled & card.task_id.startswith(_INBOX, autoescape=True),
                  literal(_INBOX_NAME) + func.substr(card.task_id, len(_INBOX) + 1)), else_=card.title)
    return or_(card.task_id.icontains(text, autoescape=True), shown.icontains(text, autoescape=True))
