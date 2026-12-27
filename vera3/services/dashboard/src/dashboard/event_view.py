"""Адреса почты из заголовка события: по ним маршрут ищет людей в графе."""
from __future__ import annotations

import re

from vera_shared.ingest.event_text import ParsedText

_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PEOPLE_KEYS = ("From", "Author", "To", "Cc")


def mail_addresses(parsed: ParsedText) -> list[str]:
    """Адреса из From/To/Cc: по ним маршрут ищет людей в графе."""
    found = {m.lower() for k in _PEOPLE_KEYS for m in _ADDRESS.findall(parsed.headers.get(k, ""))}
    return sorted(found)
