"""Names of agents and cards in the owner's journals. The screens show them and the search looks for them."""
from __future__ import annotations

from sqlalchemy import ColumnElement, case, func, literal, or_
from vera_shared.db.models_room import RoomTaskEventRow as Event
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.redact_view import redact_view

from dashboard.console.areas import PERSONAL, AreaRules, area_of

_INBOX = "vera-inbox-"
_INBOX_NAME = "Входящее "


def named_like(names: dict[str, str], text: str) -> ColumnElement[bool]:
    """SQL condition: the name of the one who acted has the text. `names` is the book of names the rows are drawn from."""
    found = [key for key, name in names.items() if text.casefold() in name.casefold()]
    key = case((func.coalesce(Event.session, "") == "", Event.agent), else_=Event.agent + "/" + Event.session)
    return func.lower(key).in_(found)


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
