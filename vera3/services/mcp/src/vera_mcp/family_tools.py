"""Private family register and narrowly scoped, write-only Room contributions."""
from __future__ import annotations

from hashlib import sha256
from typing import Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from vera_shared import family
from vera_shared.db.engine import get_session
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_block import pause_state
from vera_shared.room.task_lease import held_row

from vera_mcp.auth import REALM_SCOPE_KEY, ROOM_REALM, VERA_REALM, client_of
from vera_mcp.room_common import Ident, Instance, _room
from vera_mcp.room_oauth import configured_agents

Kind = Literal["people", "relations", "sources"]
# Two pre-existing, explicitly assigned research tasks. Keep their IDs out of public Git.
_LEGACY = frozenset({
    "a6e409af105109ee573e347ac8539cbeff9a3425302ed53f0c8b7b842a103311",
    "1585091dc11382d86364ff9cad7e0d344946094af92c4144483f429087622e14",
})


def _actor(ctx: Context, realm: str) -> str:
    actor = client_of(ctx)
    if (not actor or actor == "unknown"
            or ctx.request_context.request.scope.get(REALM_SCOPE_KEY) != realm):
        raise ToolError("Нет доступа.")
    return actor


async def family_tree(ctx: Context) -> dict[str, Any]:
    """Приватное семейное дерево владельца. Не публикуй записи в Комнате или Git."""
    _actor(ctx, VERA_REALM)
    try:
        return await family.read_tree()
    except Exception:
        raise ToolError("Семейное дерево временно недоступно.") from None


async def family_save(kind: Kind, data: dict[str, Any], ctx: Context) -> dict[str, Any]:
    """Семейное дерево. Для создания передай data без id, rev=0.
    Для правки передай полную запись с актуальными id и rev без actor и updated_at.
    sources: title, url, notes. people: name, gender (unknown/male/female), birth, death, place.
    relations: from_id, to_id, kind (parent от родителя к ребёнку, spouse, sibling, partner, other).
    Для people и relations также доступны notes, source_ids, confidence и questions.
    """
    actor = _actor(ctx, VERA_REALM)
    try:
        return await family.save(kind, data, actor=actor)
    except family.FamilyError as exc:
        raise ToolError(str(exc)) from None
    except Exception:
        raise ToolError("Не удалось сохранить запись.") from None


def _assigned(row: RoomTaskRow, actor: str) -> bool:
    if row.status != "in_progress" or row.recovery_hold or row.pending_handoff_to:
        return False
    if row.created_by == "claude-duet":
        return (actor == row.responsible == "dot"
                and sha256(row.task_id.encode()).hexdigest() in _LEGACY)
    return (row.created_by in {"owner", "vera"} and row.task_id.startswith("family-tree-")
            and (row.responsible or row.owner) == actor)


async def room_family_add(task_id: Ident, fencing_token: int, kind: Kind, data: dict[str, Any],
                          ctx: Context, instance: Instance = None) -> dict[str, Any]:
    """Только назначенному исполнителю активной семейной задачи main. Без чтения и правок.
    data без id: sources (title, url, notes), people (name, gender, birth, death, place),
    relations (from_id, to_id, kind: parent от родителя, spouse, sibling, partner, other).
    Для people и relations доступны notes, source_ids, confidence и questions.
    Возвращает только id и rev. Не помещай семейные данные в переписку и отчёты.
    """
    actor = _actor(ctx, ROOM_REALM)
    try:
        if (actor not in configured_agents(include_internal=False)
                or "id" in data or data.get("rev", 0) != 0):
            raise ValueError
        async with get_session() as db:
            row = await held_row(db, _room("main"), task_id, actor, fencing_token, instance)
            if not _assigned(row, actor) or any((await pause_state(db, "main", task_id)).values()):
                raise ValueError
            saved = await family.save(kind, data, actor=actor, session=db)
            return {"id": saved["id"], "rev": saved["rev"]}
    except Exception:
        raise ToolError("Запись не добавлена. Проверьте назначение, аренду и поля.") from None
