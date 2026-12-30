"""Read the owner's dispatcher rules for one canonical project."""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.office.routing.project_key import project_key_or_none
from vera_shared.text_limits import MAX_TEXT_CHARS

PROJECT_RULES_KIND = "inbox_project_rules"
PROJECT_RULES_MAX_CHARS = MAX_TEXT_CHARS
_ALIASES = {"muai": "vera", "it step": "itstep", "it-step": "itstep", "веранда": "veranda", "вера": "vera"}


def inbox_project_key(value: str | None) -> str | None:
    label = (value or "").strip()
    key = _ALIASES.get(label.lower()) or project_key_or_none(label)
    return None if key == "other" else key


def same_project(key: str) -> str:
    """The other names of the project, for the model. A card says muai, its rules say vera: that is not a transfer."""
    names = [name for name, target in _ALIASES.items() if target == key]
    return f" (имена {', '.join([key, *names])} означают один и тот же проект)" if names else ""


async def load_project_rules(project: str) -> str | None:
    if (key := inbox_project_key(project)) is None:
        return None
    async with get_session() as session:
        row = await session.get(ConsoleStudioItemRow, (PROJECT_RULES_KIND, key))
    text = row.body.get("text") if row else None
    return (text.strip() or None) if isinstance(text, str) else None
