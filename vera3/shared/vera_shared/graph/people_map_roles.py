"""Доказанные роли кругов: только актуальная ручная правка с квитанцией владельца."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import or_, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_graph_relations import ConnectionSuppressionRow, RelationshipRow
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.graph.edit import relationship_snapshot
from vera_shared.graph.manual_roles import MANUAL_CONFIDENCE, MANUAL_FACT
from vera_shared.graph.rel_canon import SYMMETRIC, canonical_edge

_OWNER_CLIENTS = frozenset({"console", "dashboard"})
FAMILY_ROLES = frozenset({"spouse_of", "parent_of"})
COLLEAGUE_ROLES = frozenset({"coworker_of", "boss_of", "co_founder_of"})
FRIEND_ROLES = frozenset({"friend_of"})
_CIRCLE_ROLES = FAMILY_ROLES | COLLEAGUE_ROLES | FRIEND_ROLES
_ROLE_ORDER = ("spouse_of", "parent_of", "boss_of", "co_founder_of", "coworker_of", "friend_of")


class ConfirmedRole(NamedTuple):
    predicate: str
    direction: str


def _proof_at(row: RelationshipRow, entries: list[McpAuditRow]) -> datetime | None:
    """Не считать NULL события доказательством: источник мог быть удалён.

    Более поздняя правка агента (или отмена владельцем) лишает старую запись силы.
    Откат через экран может вернуть прежнюю действующую квитанцию владельца.
    """
    if not entries:
        return None
    latest = entries[0]
    snapshot = relationship_snapshot(row)
    if latest.client not in _OWNER_CLIENTS or latest.after != snapshot:
        return None
    if latest.tool == "relationship_set":
        return latest.created_at
    if latest.tool == "undo" and any(
        entry.client in _OWNER_CLIENTS and entry.tool == "relationship_set"
        and entry.after == snapshot for entry in entries[1:]
    ):
        return latest.created_at
    return None


async def confirmed_circle_roles(center_id: int) -> dict[int, list[ConfirmedRole]]:
    """Проверить роль и её источник по текущей тройке и последней записи аудита.

    Уверенность LLM, число сообщений и совпадения имени не доказывают личную
    или рабочую роль; два извлечения одной фразы тоже не являются подтверждением.
    """
    async with get_session() as s:
        rows = list((await s.execute(select(RelationshipRow).where(
            RelationshipRow.is_current.is_(True),
            RelationshipRow.predicate.in_(_CIRCLE_ROLES),
            RelationshipRow.derived_from_event_id.is_(None),
            RelationshipRow.fact == MANUAL_FACT,
            RelationshipRow.confidence == MANUAL_CONFIDENCE,
            or_(RelationshipRow.subject_entity_id == center_id,
                RelationshipRow.object_entity_id == center_id),
        ))).scalars())
        if not rows:
            return {}
        receipts: dict[int, list[McpAuditRow]] = defaultdict(list)
        for entry in (await s.execute(select(McpAuditRow).where(
            McpAuditRow.target_kind == "relationship",
            McpAuditRow.target_id.in_([r.id for r in rows]),
            McpAuditRow.status == "applied",
        ).order_by(McpAuditRow.id.desc()))).scalars():
            if entry.target_id is not None:
                receipts[entry.target_id].append(entry)
        rejected = {
            (row.entity_b if row.entity_a == center_id else row.entity_a, row.predicate):
                row.created_at
            for row in (await s.execute(select(ConnectionSuppressionRow).where(
                or_(ConnectionSuppressionRow.entity_a == center_id,
                    ConnectionSuppressionRow.entity_b == center_id),
                ConnectionSuppressionRow.predicate.in_(_CIRCLE_ROLES),
            ))).scalars()
        }

    found: dict[int, set[ConfirmedRole]] = defaultdict(set)
    for row in rows:
        subject, predicate, obj = canonical_edge(
            row.subject_entity_id, row.predicate, row.object_entity_id)
        partner = obj if subject == center_id else subject
        if partner == center_id:
            continue
        if (proof := _proof_at(row, receipts[row.id])) is None:
            continue
        if (negative := rejected.get((partner, predicate))) is not None and negative >= proof:
            continue
        direction = "both" if predicate in SYMMETRIC else "out" if subject == center_id else "in"
        found[partner].add(ConfirmedRole(predicate, direction))

    result = {}
    for partner, roles in found.items():
        # Не разрешать противоречивое родство или иерархию случайным порядком записей.
        family = {role for role in roles if role.predicate in FAMILY_ROLES}
        if len(family) > 1:
            roles -= family
        bosses = {role for role in roles if role.predicate == "boss_of"}
        if len(bosses) > 1:
            roles -= bosses
        result[partner] = sorted(roles, key=lambda r: (_ROLE_ORDER.index(r.predicate), r.direction))
    return result
