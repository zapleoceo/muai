"""Шапка события: ингесторы пишут `Author:/From:/Chat:/Date:…\\n---\\n<тело>`.

Отрезать шапку раньше умели по копии в `graph/dedup.py` и `graph/dossiers.py`;
третьим потребителем стал гейт rel-extract (`graph/rel_policy.py`), которому
нельзя искать маркеры отношений в шапке — название чата «Веранда сотрудники»
иначе делает «сотрудником» каждого его участника.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

HEADER_KEYS = frozenset({"Author", "From", "To", "Cc", "Subject", "Chat", "Where",
                         "Date", "Direction"})
HEADER_SEPARATOR = "\n---\n"
_HEADER_LINE = re.compile(r"^([A-Za-z]+):[ \t]*(.*)$")


@dataclass(frozen=True)
class ParsedText:
    headers: dict[str, str] = field(default_factory=dict)
    body: str = ""


def parse_content(text: str | None) -> ParsedText:
    headers: dict[str, str] = {}
    lines = (text or "").splitlines()
    pos = 0
    for pos, line in enumerate(lines):
        if line.strip() == "---":
            pos += 1
            break
        match = _HEADER_LINE.match(line)
        if match is None or match.group(1) not in HEADER_KEYS:
            break
        headers[match.group(1)] = match.group(2).strip()
    else:
        pos = len(lines)
    if not headers:
        return ParsedText({}, (text or "").strip())
    return ParsedText(headers, "\n".join(lines[pos:]).strip())


def message_body(content_text: str | None) -> str:
    """Текст сообщения без шапки ингестора; без шапки — весь текст как есть."""
    if not content_text:
        return ""
    return content_text.split(HEADER_SEPARATOR, 1)[-1]
