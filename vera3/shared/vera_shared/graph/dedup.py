"""Entity deduplication utilities.

Today we have 340+ duplicate entities (15 Alex, 12 Александр, 11 Сергей)
because entity_sync upserts by (source, sender_id) — one person with multiple
TG IDs becomes N rows. This package detects duplicates.

Detection criteria (any one is enough to suggest a merge):
  1. Normalized-name match (case/space/diacritics insensitive)
  2. Phone overlap (rare — phones not always stored)
  3. Aliases overlap (one entity's username appears as another's display_name)
  4. Topic overlap: same person in multiple chats discussing same threads —
     stored separately for the LLM resolver to consider

Merging lives elsewhere: `merge_actions.apply_merge` (journal + undo) for people and agents,
`auto_merge` for pairs that need no owner.

Layout: `dedup_detect` (кандидаты), `dedup_read` (досье и контекст ревью), SQL в `dedup_store`.
Этот модуль — фасад для чтения.
"""
from __future__ import annotations

from vera_shared.db.engine import get_session
from vera_shared.graph.dedup_detect import (
    find_duplicates_by_name,
    group_alias_collisions,
    normalize_name,
)
from vera_shared.graph.dedup_read import (
    _msg_snippet,
    get_entity_context,
    get_entity_dossier,
    get_entity_dossiers,
)
from vera_shared.graph.dedup_store import _as_dict, load_handle_candidates

__all__ = [
    "_as_dict",
    "_msg_snippet",
    "find_alias_collisions",
    "group_alias_collisions",
    "find_duplicates_by_name",
    "get_entity_context",
    "get_entity_dossier",
    "get_entity_dossiers",
    "normalize_name",
]

async def find_alias_collisions(min_group: int = 2) -> list[dict]:
    """Сущности с общим @username (см. `group_alias_collisions`)."""
    # Сессию берём из глобали этого модуля: тесты подменяют `dedup.get_session`.
    rows = await load_handle_candidates(get_session, min_group)
    return group_alias_collisions(rows, min_group)
