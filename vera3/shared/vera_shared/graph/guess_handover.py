"""Догадки о двойниках решает агент в Офисе, а не владелец.

Одна карточка на пачку новых предложений. Какие номера уже отданы, помнят строки `mcp_audit`:
именно номера, а не граница, потому что отмена слияния возвращает предложение с прежним номером. В карточке только номера: имена агент читает в Пульте.
"""
from __future__ import annotations

from hashlib import sha256
from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_mcp import McpAuditRow
from vera_shared.graph.identity_store import list_pending_suggestions
from vera_shared.journal import audit
from vera_shared.office.acl import OfficePrincipal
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


async def handed_ids() -> tuple[set[int], int]:
    """Номера предложений, отданных в Офис, и граница старых записей: в них списка нет, отдано всё до `target_id`."""
    async with get_session() as s:
        rows = (await s.execute(select(McpAuditRow.args, McpAuditRow.target_id).where(
            McpAuditRow.tool == TOOL))).all()
    return ({i for args, _ in rows for i in args.get("ids", ())},
            max((last for args, last in rows if "ids" not in args), default=0))


async def waiting_guesses() -> list[dict[str, Any]]:
    """Нерешённые предложения, которых в Офисе ещё нет, по порядку номеров."""
    handed, up_to = await handed_ids()
    return sorted((g for g in await list_pending_suggestions() if g["id"] > up_to and g["id"] not in handed),
                  key=lambda g: g["id"])


async def hand_over() -> str | None:
    """Завести карточку на новые догадки. Нечего отдавать: None."""
    guesses = (await waiting_guesses())[:MAX_IN_CARD]
    if not guesses:
        return None
    lines = "\n".join(f"{g['id']}: {g['entity_a']}, {g['entity_b']}" for g in guesses)
    # Имя из состава: повтор после сбоя найдёт ту же карточку, другой состав получит свою.
    task_id = f"merge-guesses-{sha256(lines.encode()).hexdigest()[:12]}"
    await submit(PRINCIPAL, key=task_id, task_id=task_id,
                 title=f"Проверить возможных двойников: {len(guesses)}", body=_BODY + lines,
                 origin={"channel": "graph"}, result_recipient={"channel": "console"})
    async with get_session() as s:
        await audit.record(s, client=PRINCIPAL.name, tool=TOOL, args={"task_id": task_id, "ids": [g["id"] for g in guesses]},
                           kind="handover", target_id=guesses[-1]["id"], before=None, after=None)
    return task_id
