"""«Дубли»: очередь проверки пар, слияние и «разные люди» по одной паре."""
from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.graph.identity import run_identity_analysis
from vera_shared.graph.merge_actions import apply_merge, preview_merge
from vera_shared.graph.merge_candidates import entity_summaries, recommend_keep
from vera_shared.graph.merge_errors import MergeError
from vera_shared.graph.merge_guard import MergeBlocked
from vera_shared.graph.suggestions import reject_pair
from vera_shared.redact_view import redact_tree

from dashboard.console.vera.gate import CLIENT, WRITE, section_router
from dashboard.console.vera.suggestions_repo import decide_suggestion, suggestion_waits
from dashboard.duplicates_repo import load_queue, pair_dossiers
from dashboard.people_undo import CONSOLE_UNDO, remember_edit
from dashboard.roster_sync import (
    RosterSyncUnavailable,
    roster_sync_status,
    start_roster_sync,
)

log = logging.getLogger(__name__)
router = section_router()
_analysis: dict[str, Any] = {"running": False}
_background: set[asyncio.Task[None]] = set()
EntityId = Annotated[int, Query(ge=1, le=2**63 - 1)]
_Id = Annotated[int, Field(ge=1, le=2**63 - 1)]


class PairBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    a: _Id
    b: _Id
    keep: _Id | None = None
    suggestion_id: _Id | None = None


@router.get("/duplicates")
async def vera_duplicates() -> dict[str, Any]:
    queue = await load_queue()
    return {"items": [{"a": i.a, "b": i.b, "kind": i.kind, "reason": i.reason,
                       "confidence": i.confidence, "suggestion_id": i.suggestion_id} for i in queue],
            "analysis_running": _analysis["running"]}


@router.get("/duplicates/pair")
async def vera_duplicate_pair(a: EntityId, b: EntityId, keep: EntityId | None = None) -> dict[str, Any]:
    summaries = await entity_summaries([a, b])
    if a == b or len(summaries) < 2:
        raise HTTPException(404, "Одной из карточек уже нет: пара устарела")
    recommended = recommend_keep(summaries[a], summaries[b])
    chosen = keep if keep in (a, b) else recommended
    try:
        plan = await preview_merge(chosen, [b if chosen == a else a], "пульт: предпросмотр очереди")
    except MergeError as error:
        raise HTTPException(409, f"Эти карточки объединить нельзя: {error}.") from error
    return redact_tree({"people": [summaries[a], summaries[b]], "keep": chosen, "recommended_keep": recommended,
                        "dossiers": {str(k): v for k, v in (await pair_dossiers(a, b)).items()},
                        "counts": plan["counts"], "blockers": plan["blockers"],
                        "would_be_refused": plan["would_be_refused"]})


@router.post("/duplicates/merge", dependencies=WRITE)
async def vera_duplicate_merge(body: PairBody, response: Response) -> dict[str, Any]:
    keep = body.keep
    if keep not in (body.a, body.b):
        raise HTTPException(422, "Нужно выбрать, какая карточка остаётся")
    drop = body.b if keep == body.a else body.a
    # Само предложение убирает слияние, в своей транзакции: после любого сбоя пара остаётся в очереди.
    if body.suggestion_id and not await suggestion_waits(body.suggestion_id):
        raise HTTPException(409, "Это предложение уже решено")
    try:
        result = await apply_merge(keep, [drop], "пульт: очередь проверки дублей", CLIENT)
    except MergeBlocked as error:
        raise HTTPException(409, "Объединение не выполнено: в паре владелец или карточка с узлами личности. "
                                 "Такое делается только вручную.") from error
    except MergeError as error:
        raise HTTPException(409, f"Объединение не выполнено: {error}.") from error
    except Exception as error:
        # Текст ошибки базы содержит параметры запроса, то есть личные данные.
        log.error("дубли: слияние не выполнено, %s", type(error).__name__)
        raise HTTPException(503, "Объединение не выполнено: база занята или недоступна. Пара осталась в очереди, "
                                 "попробуйте ещё раз.") from error
    remember_edit(response, [result["audit_id"]], CONSOLE_UNDO)
    return {"ok": True, "audit_ids": [result["audit_id"]]}


@router.post("/duplicates/reject", dependencies=WRITE)
async def vera_duplicate_reject(body: PairBody) -> dict[str, bool]:
    if body.suggestion_id:
        if not await decide_suggestion(body.suggestion_id, "rejected"):
            raise HTTPException(409, "Это предложение уже решено")
    else:
        await reject_pair(body.a, body.b, "пульт: владелец отметил разными людьми")
    return {"ok": True}


async def _analysis_job() -> None:
    try:
        await run_identity_analysis()
    except Exception:
        log.exception("анализ дублей не удался")
    finally:
        _analysis["running"] = False


@router.post("/duplicates/analyze", dependencies=WRITE)
async def vera_duplicates_analyze() -> dict[str, bool]:
    """Один анализ за раз; повторное нажатие ничего не запускает."""
    started = not _analysis["running"]
    if started:
        _analysis["running"] = True
        task = asyncio.create_task(_analysis_job())
        _background.add(task)
        task.add_done_callback(_background.discard)
    return {"running": True, "started": started}


@router.post("/duplicates/roster-sync", dependencies=WRITE)
async def vera_roster_sync() -> dict[str, Any]:
    """Опросить участников проектных групп; второй опрос поверх идущего юзербот не начнёт."""
    try:
        return await start_roster_sync()
    except RosterSyncUnavailable as error:
        raise HTTPException(502, "Запуск опроса не подтверждён: приём Telegram не дал понятного ответа") from error


@router.get("/duplicates/roster-sync")
async def vera_roster_sync_status() -> dict[str, Any]:
    """Идёт ли опрос и числа прошлого; ничего не запускает."""
    try:
        return await roster_sync_status()
    except RosterSyncUnavailable as error:
        raise HTTPException(502, "Состояние опроса неизвестно: приём Telegram не дал понятного ответа") from error
