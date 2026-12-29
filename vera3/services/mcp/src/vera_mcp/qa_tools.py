"""Separate Room submission and trusted Acer worker MCP surfaces."""
from __future__ import annotations

import asyncio
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.room import (
    qa_independence,
    qa_no_code,
    qa_queue,
    qa_release,
    qa_submit,
    qa_take,
    qa_verdict,
)
from vera_shared.room.qa import Repository
from vera_shared.room.qa_broker import check
from vera_shared.room.qa_inventory import package_branch, valid_branch
from vera_shared.room.task_errors import TaskBusy

from vera_mcp.auth import client_of
from vera_mcp.qa_worker import manual_proof, wake_review
from vera_mcp.qa_worker import submission_head as last_sha
from vera_mcp.room_common import Ident, Instance, Room, _room

Sha = Annotated[str, Field(pattern="^[a-f0-9]{40}$")]
Positive = Annotated[int, Field(gt=0)]


async def room_task_qa_submit(task_id: Ident, fencing_token: Positive, repo: Repository,
                              pr: Positive, sha: Sha, ctx: Context, room: Room = "main",
                              instance: Instance = None, source_pr: Positive | None = None,
                              source_sha: Sha | None = None) -> dict[str, Any]:
    """Отдать код на независимый ОТК, сохранив аренду. Для пакета укажите исходные source_pr и source_sha карточки."""
    lease: dict[str, Any] = {"room": _room(room), "task_id": task_id, "agent": client_of(ctx),
                            "fencing_token": fencing_token, "repo": repo, "instance": instance}
    head, draft, *branch = await last_sha(repo, pr, sha) if await qa_submit.may_read_pr(**lease) else (sha, False)
    if repo == "muai" and branch and not valid_branch(branch[0]):
        raise TaskBusy("GitHub не подтвердил ветку PR. Сдача отложена.")
    batch = repo == "muai" and bool(branch and package_branch(branch[0]))
    result = await qa_submit.submit(**lease, pr=pr, sha=head, batch=batch, source_pr=source_pr, source_sha=source_sha)
    if head != sha:
        result |= {"sha": head, "note": "Сдан последний SHA этого PR на GitHub."}
    if draft:
        result["draft"] = "PR в черновике. ОТК его проверит, для слияния сними черновик: gh pr ready."
    if result.pop("urgent", False):
        wake_review()
    return result


async def room_task_qa_available(ctx: Context, after: Annotated[int, Field(ge=0)] = 0,
                                 room: Room = "main", instance: Instance = None) -> dict[str, Any]:
    """Чужие сдачи, которые можно взять на проверку, и свои резервы. Проверяет любой агент, кроме автора.
    Следующая страница по последнему revision."""
    return {"items": await qa_queue.pending(_room(room), after, reviewer=client_of(ctx), instance=instance)}


async def room_task_qa_take(task_id: Ident, revision: Positive, sha: Sha, ctx: Context,
                            room: Room = "main", instance: Instance = None) -> dict[str, Any]:
    """Взять чужой актуальный PR на независимую проверку на 20 минут. Вернёт новый revision."""
    result = await qa_take.take(_room(room), task_id, revision, sha, client_of(ctx), instance)
    if result.pop("urgent"):
        asyncio.get_running_loop().call_later(qa_independence.RESERVE.total_seconds(), wake_review)
    return result


async def room_task_qa_verdict(task_id: Ident, revision: Positive, sha: Sha, ci: Positive,
                               approved: Annotated[bool, Field(strict=True)],
                               reason: Annotated[str, Field(min_length=1, max_length=1500)], ctx: Context,
                               room: Room = "main", instance: Instance = None) -> dict[str, Any]:
    """Заключение по взятой проверке: revision резерва, полный SHA, ci — ID запуска GitHub Actions, reason — что проверено."""
    reviewer = client_of(ctx)
    room = _room(room)
    item = await qa_take.assignment(room, task_id, revision, reviewer, sha, instance)
    if item.get("status") == "stale":
        return item
    evidence = await manual_proof(item, ci, approved)
    return await qa_verdict.finish(room, task_id, revision, approved, reason, reviewer=reviewer, instance=instance,
                                   evidence=evidence)


async def room_task_qa_no_code(task_id: Ident, reason: Annotated[str, Field(min_length=1, max_length=1500)],
                               ctx: Context, room: Room = "main", instance: Instance = None) -> dict[str, Any]:
    """Подтвердить, что чужая задача с qa_required выполнена без изменения кода и PR.
    reason — что проверено. После сдачи PR недоступно, нужен обычный ОТК."""
    return await qa_no_code.confirm_no_code(room=_room(room), task_id=task_id, reviewer=client_of(ctx),
                                            reason=reason, instance=instance)


async def qa_pending(after: int = 0) -> dict[str, Any]:
    """Read pending versioned reviews in the main room."""
    return {"items": await qa_queue.pending(_room("main"), after)}


async def qa_check(task_id: Ident, revision: Positive, ci: Positive, base: Sha, tree: Sha,
                   diff: Annotated[str, Field(max_length=60000)]) -> dict[str, Any]:
    """Submit a CI-verified PR diff from Acer or poll its existing Broker job."""
    return await check(_room("main"), task_id, revision, ci, base, tree, diff)


async def qa_delivery(task_id: Ident, revision: Positive, sha: Sha, merge: Sha, tree: Sha,
                      ci: Positive, deploy: Positive, probe: int) -> dict[str, Any]:
    """Record an exact checked merge and verified rollout from Acer."""
    return await qa_release.delivery(_room("main"), task_id, revision, sha, merge, tree, ci, deploy, probe)


QA_ROOM_TOOLS = (room_task_qa_submit, room_task_qa_available, room_task_qa_take, room_task_qa_verdict,
                 room_task_qa_no_code)
QA_WORKER_TOOLS = (qa_pending, qa_check, qa_delivery)
