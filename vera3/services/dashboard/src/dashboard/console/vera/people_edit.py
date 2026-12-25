"""«Люди»: слияние, перенос связей, правка ролей и пересчёт тем. Подтверждение — за владельцем."""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.db.engine import get_session
from vera_shared.graph.clusters import recompute_clusters
from vera_shared.graph.connection_actions import break_role, reject_inferred
from vera_shared.graph.edit import GraphEditError
from vera_shared.graph.manual_roles import set_manual_role
from vera_shared.graph.merge_actions import apply_merge, preview_merge
from vera_shared.graph.merge_candidates import entity_summaries, recommend_keep
from vera_shared.graph.merge_errors import MergeError
from vera_shared.graph.merge_guard import MergeBlocked
from vera_shared.graph.relationship_move import (
    move_relationships,
    name_evidence,
    preview_move,
)
from vera_shared.journal.audit import AuditNotFound
from vera_shared.journal.undo import UndoRefused, undo_entry
from vera_shared.redact_view import redact_tree

from dashboard.console.vera.gate import CLIENT, WRITE, section_router
from dashboard.people_undo import CONSOLE_UNDO, forget_edit, matches_edit, remember_edit

log = logging.getLogger(__name__)
router = section_router()
REASON = "пульт: объединено владельцем из карточки"
_recluster: dict[str, bool] = {"running": False}
_background: set[asyncio.Task[None]] = set()
EntityId = Annotated[int, Field(ge=1, le=2**63 - 1)]


class _Form(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MergePair(_Form):
    a: EntityId
    b: EntityId
    keep_id: EntityId | None = None


class MergeApply(_Form):
    keep_id: EntityId
    drop_id: EntityId


class MovePair(_Form):
    from_id: EntityId
    to_id: EntityId


class MoveApply(MovePair):
    rel_ids: Annotated[list[EntityId], Field(min_length=1, max_length=200)]


class BreakRole(_Form):
    entity_a: EntityId
    entity_b: EntityId
    predicate: Annotated[str, Field(min_length=1, max_length=80)]
    rel_ids: Annotated[list[EntityId], Field(min_length=1, max_length=20)]


class RolePair(_Form):
    entity_a: EntityId
    entity_b: EntityId
    predicate: Annotated[str | None, Field(max_length=80)] = None


class SetRole(_Form):
    entity_a: EntityId
    entity_b: EntityId
    role: Annotated[str, Field(min_length=1, max_length=40)]


def _refused(error: Exception) -> HTTPException:
    return HTTPException(409, str(error))


@router.post("/people/merge/preview", dependencies=WRITE)
async def vera_merge_preview(body: MergePair) -> dict[str, Any]:
    people = await entity_summaries([body.a, body.b])
    if body.a == body.b or len(people) != 2:
        raise _refused(MergeError("нужны две разные существующие карточки"))
    recommended = recommend_keep(people[body.a], people[body.b])
    keep = body.keep_id if body.keep_id in (body.a, body.b) else recommended
    drop = body.b if keep == body.a else body.a
    try:
        plan = await preview_merge(keep, [drop], REASON)
    except MergeError as error:
        raise _refused(error) from error
    return redact_tree({"keep": people[keep], "drop": people[drop], "recommended_keep": recommended,
                        "counts": plan["counts"], "blockers": plan["blockers"],
                        "would_be_refused": plan["would_be_refused"]})


@router.post("/people/merge/apply", dependencies=WRITE)
async def vera_merge_apply(body: MergeApply, response: Response) -> dict[str, Any]:
    try:
        result = await apply_merge(body.keep_id, [body.drop_id], REASON, CLIENT)
    except (MergeBlocked, MergeError) as error:
        raise _refused(error) from error
    remember_edit(response, [result["audit_id"]], CONSOLE_UNDO)
    return {"ok": True, "audit_ids": [result["audit_id"]], "counts": result["counts"]}


@router.post("/people/move/preview", dependencies=WRITE)
async def vera_move_preview(body: MovePair) -> dict[str, Any]:
    people = await entity_summaries([body.from_id, body.to_id])
    if body.from_id == body.to_id or len(people) != 2:
        raise _refused(GraphEditError("нужны две разные существующие карточки"))
    rows = await name_evidence(body.from_id)
    outcomes = {o["rel_id"]: o["outcome"] for o in
                (await preview_move(body.from_id, body.to_id, [r["rel_id"] for r in rows]) if rows else [])}
    return redact_tree({"from": people[body.from_id], "to": people[body.to_id],
                        "relationships": [{**r, "outcome": outcomes.get(r["rel_id"])} for r in rows]})


@router.post("/people/move/apply", dependencies=WRITE)
async def vera_move_apply(body: MoveApply, response: Response) -> dict[str, Any]:
    try:
        audit_ids = await move_relationships(body.from_id, body.to_id, body.rel_ids, CLIENT)
    except GraphEditError as error:
        raise _refused(error) from error
    remember_edit(response, audit_ids, CONSOLE_UNDO)
    return {"ok": True, "audit_ids": audit_ids}


@router.post("/people/connection/break", dependencies=WRITE)
async def vera_connection_break(body: BreakRole, response: Response) -> dict[str, Any]:
    try:
        ids = await break_role(body.entity_a, body.entity_b, body.predicate, body.rel_ids, CLIENT)
    except GraphEditError as error:
        raise _refused(error) from error
    remember_edit(response, ids, CONSOLE_UNDO)
    return {"ok": True, "audit_ids": ids}


@router.post("/people/connection/reject", dependencies=WRITE)
async def vera_connection_reject(body: RolePair, response: Response) -> dict[str, Any]:
    try:
        audit_id = await (reject_inferred(body.entity_a, body.entity_b, CLIENT, body.predicate)
                          if body.predicate else reject_inferred(body.entity_a, body.entity_b, CLIENT))
    except GraphEditError as error:
        raise _refused(error) from error
    remember_edit(response, [audit_id] if audit_id else [], CONSOLE_UNDO)
    return {"ok": True, "audit_ids": [audit_id] if audit_id else []}


@router.post("/people/connection/set", dependencies=WRITE)
async def vera_connection_set(body: SetRole, response: Response) -> dict[str, Any]:
    try:
        audit_id = await set_manual_role(body.entity_a, body.entity_b, body.role, CLIENT)
    except GraphEditError as error:
        raise _refused(error) from error
    remember_edit(response, [audit_id], CONSOLE_UNDO)
    return {"ok": True, "audit_ids": [audit_id]}


class UndoBody(_Form):
    audit_ids: Annotated[list[EntityId], Field(min_length=1, max_length=20)]


@router.post("/people/undo", dependencies=WRITE)
async def vera_people_undo(body: UndoBody, request: Request, response: Response) -> dict[str, Any]:
    """«Вернуть» сразу после слияния или правки роли; журнал правок сюда не входит."""
    if not matches_edit(request, body.audit_ids, CONSOLE_UNDO):
        raise HTTPException(409, "Можно вернуть только последнюю правку людей в течение пяти минут")
    undone: list[int] = []
    try:
        for audit_id in body.audit_ids:
            async with get_session() as s:
                await undo_entry(s, audit_id, CLIENT, force=False)
            undone.append(audit_id)
    except (UndoRefused, AuditNotFound, GraphEditError) as error:
        raise HTTPException(409, f"{error}. Возвращено: {len(undone)}") from error
    forget_edit(response, CONSOLE_UNDO)
    return {"ok": True, "undone": undone}


async def _recluster_job() -> None:
    try:
        await recompute_clusters()
    except Exception:
        log.exception("пересчёт тем графа не удался")
    finally:
        _recluster["running"] = False


@router.post("/people/recluster", dependencies=WRITE)
async def vera_recluster() -> dict[str, bool]:
    """Один пересчёт за раз; повторное нажатие ничего не запускает."""
    started = not _recluster["running"]
    if started:
        _recluster["running"] = True
        task = asyncio.create_task(_recluster_job())
        _background.add(task)
        task.add_done_callback(_background.discard)
    return {"running": True, "started": started}
