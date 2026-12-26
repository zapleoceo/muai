"""Поиск кандидатов в дубли: нормализация имени и общий @username."""
from __future__ import annotations

import re
import unicodedata

from vera_shared.graph.dedup_store import _as_dict


def normalize_name(s: str) -> str:
    """Case-fold, strip diacritics, collapse whitespace.

    'Алексей Перейлов'  → 'алексеи переилов'
    'Alexey  Samoilov'  → 'alexey samoilov'
    """
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s).lower()
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"\s+", " ", s).strip()
    # ё→е, й→и are different codepoints — fold to base letter for fuzzy match
    return s.replace("ё", "е").replace("й", "и")


def group_alias_collisions(rows: list[dict], min_group: int = 2) -> list[dict]:
    """Groups of DIFFERENT entities sharing one lowercased @username.

    This is the high-precision "real duplicate" signal: a bare name match
    mostly catches same first-name namesakes, almost always different people.
    A shared @username means the same
    Telegram object surfaced twice — typically a channel that posts under its
    own handle, creating both a `channel` and a `person` entity for one handle.
    Grouped in Python (not SQL JSON operators) so it stays portable to the
    SQLite test engine.
    """
    groups: dict[str, list[dict]] = {}
    for r in rows:
        attrs = _as_dict(r["attributes"])
        uname = (attrs.get("username") or "").strip().lower()
        if not uname:
            continue
        groups.setdefault(uname, []).append(
            {"id": r["id"], "name": r["name"], "type": r["type"]}
        )

    out = [
        {"username": uname, "candidates": members, "size": len(members)}
        for uname, members in groups.items()
        if len(members) >= min_group
    ]
    out.sort(key=lambda g: -g["size"])
    return out
