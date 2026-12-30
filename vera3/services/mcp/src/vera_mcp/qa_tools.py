"""Сдача PR в выпуск. Проверки кода нет: инструмент сохранил прежнее имя, его вызывают исполнители."""
from __future__ import annotations

import logging
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office.mail_intake import ci_github
from vera_shared.room import qa_submit
from vera_shared.room.qa import SHA, Repository

from vera_mcp.auth import client_of
from vera_mcp.room_common import Ident, Instance, Room, _room

log = logging.getLogger(__name__)
Sha = Annotated[str, Field(pattern="^[a-f0-9]{40}$")]
Positive = Annotated[int, Field(gt=0)]


async def last_sha(repo: str, pr: int, sha: str) -> tuple[str, bool]:
    """(the last SHA of the pull request on GitHub, is it a draft). One request.

    The submitted SHA when GitHub does not answer: the release itself follows the pull request later."""
    try:
        async with ci_github.client() as http:
            response = await http.get(f"/repos/zapleoceo/{repo}/pulls/{pr}")
            pull = response.raise_for_status().json()
        head, draft = pull["head"]["sha"], pull["draft"] is True
        return (head if SHA.fullmatch(head) else sha), draft
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        log.warning("hand-in of %s#%s not checked: %s", repo, pr, type(exc).__name__)
        return sha, False


async def room_task_qa_submit(task_id: Ident, fencing_token: Positive, repo: Repository,
                              pr: Positive, sha: Sha, ctx: Context, room: Room = "main",
                              instance: Instance = None) -> dict[str, Any]:
    """Сдать PR: сервер сольёт его по зелёному CI, выложит и закроет карточку, проверки кода нет. Карточку уже держит
    office-release: следующий её PR сдай с прежним fencing_token."""
    lease: dict[str, Any] = {"room": _room(room), "task_id": task_id, "agent": client_of(ctx),
                            "fencing_token": fencing_token, "repo": repo, "instance": instance}
    head, draft = await last_sha(repo, pr, sha) if await qa_submit.may_read_pr(**lease) else (sha, False)
    result = await qa_submit.hand_in(**lease, pr=pr, sha=head)
    if head != sha:
        result |= {"sha": head, "note": "Сдан последний SHA этого PR на GitHub."}
    if draft:
        result["draft"] = "PR в черновике: чтобы сервер его слил, сними черновик: gh pr ready."
    return result


QA_ROOM_TOOLS = (room_task_qa_submit,)
