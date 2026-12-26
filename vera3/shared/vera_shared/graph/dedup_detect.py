"""Поиск кандидатов в дубли: нормализация имени и общий @username."""
from __future__ import annotations

import re
import unicodedata

from vera_shared.graph.collision_groups import collect_groups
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
    `rows` are the candidates already narrowed by the database
    (`load_handle_candidates`); this is the exact Python regrouping step of
    `collision_groups`.
    """
    return collect_groups(
        (((_as_dict(r["attributes"]).get("username") or "").strip().lower(),
          {"id": r["id"], "name": r["name"], "type": r["type"]}) for r in rows),
        "username", min_group)
