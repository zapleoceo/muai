"""Догадки о двойниках решает агент в Офисе, а не владелец.

Одна карточка на пачку новых предложений. До какого номера предложения уже отданы, помнит строка
`mcp_audit`. В карточке только номера: имена агент читает в Пульте.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.graph.identity_store import list_pending_suggestions
from vera_shared.journal import audit
from vera_shared.office.acl import OfficePrincipal
from vera_shared.office.intake_common import IntakeConflict
from vera_shared.office.task_intake import submit

TOOL = "merge_guesses"
#: Личный проект: такие карточки ведут DOT и Claude Duet, у них есть доступ к Пульту.
PRINCIPAL = OfficePrincipal("vera_graph", "personal")
#: Весь список помещается в `next_action` карточки (2000 знаков).
MAX_IN_CARD = 40
_BODY = ("Проверь пары карточек графа: один это человек (или чат) или разные. Это догадки по имени, "
         "владельца не спрашивай.\n"
         "Смотри: pult_call GET vera/duplicates/pair (query a, b). Один: POST vera/duplicates/merge "
         "(body a, b, keep, suggestion_id), слияние отменяется через undo. Разные или доказательств "
         "нет: POST vera/duplicates/reject (body a, b, suggestion_id).\n"
         "Пары (suggestion_id: a, b):\n")


async def handed_up_to() -> int:
    """Последний номер предложения, отданный в Офис; 0, пока не отдавали."""
    async with get_session() as s:
        return (await s.execute(select(func.max(McpAuditRow.target_id)).where(
            McpAuditRow.tool == TOOL))).scalar_one() or 0


async def waiting_guesses() -> list[dict[str, Any]]:
    """Нерешённые предложения, которых в Офисе ещё нет, по порядку номеров."""
    last = await handed_up_to()
    return sorted((g for g in await list_pending_suggestions() if g["id"] > last),
                  key=lambda g: g["id"])


async def hand_over() -> str | None:
    """Завести карточку на новые догадки. Нечего отдавать: None."""
    guesses = (await waiting_guesses())[:MAX_IN_CARD]
    if not guesses:
        return None
    last = guesses[-1]["id"]
    task_id = f"merge-guesses-{last}"
    lines = "\n".join(f"{g['id']}: {g['entity_a']}, {g['entity_b']}" for g in guesses)
    try:
        await submit(PRINCIPAL, key=task_id, task_id=task_id,
                     title=f"Проверить возможных двойников: {len(guesses)}", body=_BODY + lines,
                     origin={"channel": "graph"}, result_recipient={"channel": "console"})
    except IntakeConflict as error:
        if error.code != "payload_mismatch":   # карточка уже есть, прошлый проход не успел отметить
            raise
    async with get_session() as s:
        await audit.record(s, client=PRINCIPAL.name, tool=TOOL, args={"task_id": task_id},
                           kind="handover", target_id=last, before=None, after=None)
    return task_id
