"""Department tools for Threads, sharing the Hub connector's switch and credentials."""
from __future__ import annotations

from functools import partial
from typing import Any

import httpx
from fastapi import HTTPException
from pydantic import Field
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.threads import service
from vera_shared.threads.api import ThreadsAPI, ThreadsError

from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.plans import Form


class Page(Form):
    limit: int = 25
    after: str = ""


class Post(Form):
    post_id: str = Field(pattern=r"^[0-9]+$")


class Replies(Post):
    after: str = ""


class Manage(Post):
    hide: bool


class Search(Page):
    query: str = Field(min_length=1)


class Publish(Form):
    text: str = ""
    images: list[str] = Field(default_factory=list)
    reply_to_id: str | None = None


class Container(Form):
    container_id: str = Field(pattern=r"^[0-9]+$")


FORMS = {"profile": Form, "posts": Page, "replies": Replies, "mentions": Page,
         "insights": Post, "search": Search, "publish": Publish, "manage_reply": Manage, "delete": Post,
         "publish_container": Container}
WRITES = {"publish", "publish_container", "manage_reply", "delete"}
TITLES = {"profile": "Профиль Threads", "posts": "Свои посты Threads", "replies": "Ответы на пост",
          "mentions": "Упоминания в Threads", "insights": "Статистика поста Threads",
          "search": "Поиск в Threads", "publish": "Опубликовать пост или ответ в Threads",
          "manage_reply": "Скрыть или вернуть ответ в Threads", "delete": "Удалить свой пост Threads",
          "publish_container": "Завершить публикацию медиа в Threads"}


async def run(operation: str, request_id: str = "", **arguments: Any) -> dict[str, Any]:
    if not any((u.project, u.slug) == ("vera", "threads") and u.enabled for u in await list_upstreams()):
        raise HTTPException(409, "Включите коннектор Threads в Хабе")
    try:
        async with httpx.AsyncClient(trust_env=False) as http:
            # Department actions already contain the exact text recorded in the journal.
            return await service.call(operation, {k: v for k, v in arguments.items() if v is not None},
                                      ThreadsAPI(http), locked=True)
    except ThreadsError as exc:
        raise HTTPException(502, str(exc)) from None


def entries() -> list[tuple[str, str, Any, type[Form], bool]]:
    return [("threads." + name, TITLES[name], partial(run, name), form, name in WRITES)
            for name, form in FORMS.items()]


async def enable_editor() -> None:
    from dashboard.console.department.routing import GRANT

    async with st.atomic():
        if await st.find("connector_setup", "threads_editor"):
            return
        current = await st.find(GRANT, "staff-beer-ai")
        current = current or {"tools": [], "documents": [], "rev": 0}
        await st.edit(GRANT, "staff-beer-ai", current["rev"], {
            **current, "tools": list(dict.fromkeys([*current["tools"],
                                                   *("threads." + key for key in FORMS)])),
        })
        await st.put("connector_setup", "threads_editor", {"initialized": True})
