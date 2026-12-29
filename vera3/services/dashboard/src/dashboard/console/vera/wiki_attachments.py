"""Вложения разделов Wiki для владельца: список, открытие, привязка и отвязка. Оригинал остаётся у события."""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import HTTPException, Query, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.db.engine import get_session
from vera_shared.knowledge import notes_repo
from vera_shared.knowledge.attachments import PHOTO_SECTION, Attachments
from vera_shared.knowledge.entity_keys import entity_key
from vera_shared.knowledge.event_media import EventMedia
from vera_shared.knowledge.notes import NoteError
from vera_shared.redact_view import redact_tree

from dashboard.console.inbox.message import file_response, read_files
from dashboard.console.vera.gate import WRITE, owner_entity_id, section_router
from dashboard.console.vera.wiki import OWNER
from dashboard.source_registry import resolve_source

router = section_router()
PAGE = 20
_Asset = Annotated[str, Field(min_length=1, max_length=256)]


class AttachBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: _Asset
    caption: str = Field("", max_length=1000)
    purpose: str = Field("", max_length=1000)


class DetachBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    asset_id: _Asset


@asynccontextmanager
async def _service() -> AsyncIterator[Attachments]:
    try:
        async with get_session() as db:
            yield Attachments(db, OWNER, EventMedia(read_files))
    except NoteError as error:
        raise HTTPException(404, "Раздел или файл недоступен") from error


@router.get("/wiki-sections/{section}/attachments")
async def vera_wiki_attachments(section: int, offset: Annotated[int, Query(ge=0, le=1_000_000)] = 0) -> dict[str, Any]:
    async with _service() as service:
        page = await service.listing(section, offset, PAGE)
    items = [{key: item[key] for key in ("asset_id", "kind", "name", "date", "size", "caption", "purpose")}
             | {"source": resolve_source(item["source"]).title} for item in page["attachments"]]
    return redact_tree({**page, "attachments": items})


@router.get("/wiki-sections/{section}/file")
async def vera_wiki_file(section: int, asset: Annotated[str, Query(min_length=1, max_length=256)]) -> Response:
    async with _service() as service:
        media, data = await service.content(section, asset, "download")
    if media.kind == "link":
        return RedirectResponse(data.decode(), 303, {"Cache-Control": "private, no-store",
                                                     "Referrer-Policy": "no-referrer"})
    return file_response(media.name, media.mime, data)


@router.post("/wiki-sections/{section}/attachments", dependencies=WRITE)
async def vera_wiki_attach(section: int, body: AttachBody) -> dict[str, str]:
    async with _service() as service:
        return {"asset_id": await service.attach(section, body.reference, body.caption, body.purpose, True)}


@router.post("/wiki-sections/{section}/detach", dependencies=WRITE)
async def vera_wiki_detach(section: int, body: DetachBody) -> dict[str, bool]:
    async with _service() as service:
        await service.detach(section, body.asset_id, True)
    return {"ok": True}


@router.post("/wiki-photo-section", dependencies=WRITE)
async def vera_wiki_photo_section() -> dict[str, int]:
    """Личный раздел для фото на странице «Про меня»; повторный вызов вернёт тот же раздел."""
    owner = await owner_entity_id()
    if owner is None:
        raise HTTPException(409, "Ваша карточка в «Людях» не найдена")
    try:
        async with get_session() as db:
            section, _ = await notes_repo.create_section(db, OWNER, entity_key(owner), PHOTO_SECTION, personal=True,
                                                         confirmed=True)
    except NoteError as error:
        raise HTTPException(409, "Раздел не создан. Проверьте вашу карточку в «Людях»") from error
    return {"id": section.id}
