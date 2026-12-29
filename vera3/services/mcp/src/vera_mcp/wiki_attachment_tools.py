"""Attachment tools on the existing authenticated Wiki realm."""
from __future__ import annotations

from base64 import b64encode
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from pydantic import Field
from vera_shared.db.engine import get_session
from vera_shared.knowledge.attachments import Attachments, PrivateMedia
from vera_shared.knowledge.notes import NoteError, Refused

from vera_mcp.wiki_hub_tools import (
    Limit,
    Offset,
    TopicKey,
    _actor,
    _fail,
    wiki_section_create,
    wiki_topic,
)

Section = Annotated[int, Field(ge=1)]
Reference = Annotated[str, Field(min_length=1, max_length=256)]
Annotation = Annotated[str, Field(max_length=1000)]


def register_attachment_tools(server: Any, source: PrivateMedia) -> None:
    @asynccontextmanager
    async def session(ctx: Context, tool: str):
        actor = await _actor(ctx, tool)
        try:
            async with get_session() as db:
                yield Attachments(db, actor, source)
        except (NoteError, Refused) as error:
            raise _fail(error) from None

    async def topic(ctx: Context, key: TopicKey, offset: Offset = 0, limit: Limit = 50) -> dict:
        page = await wiki_topic(ctx, key, offset, limit)
        for section in page["sections"]:
            section["attachments"] = {"tool": "wiki_attachment_list",
                                      "arguments": {"section_id": section["section_id"]}}
        return page

    async def wiki_attachment_list(ctx: Context, section_id: Section, offset: Offset = 0,
                                   limit: Limit = 20) -> dict:
        """List currently readable canonical assets attached to this Wiki section."""
        async with session(ctx, "wiki_attachment_list") as service:
            return await service.listing(section_id, offset, limit)

    async def wiki_attachment_file(ctx: Context, section_id: Section, asset_id: Reference,
                                  action: Literal["preview", "download"]) -> dict:
        """Read a protected preview or download through the authenticated session."""
        async with session(ctx, "wiki_attachment_file") as service:
            data = await service.content(section_id, asset_id, action)
        return {"encoding": "base64", "data": b64encode(data).decode("ascii")}

    async def wiki_attachment_attach(ctx: Context, section_id: Section, reference: Reference,
                                     confirmed: bool, caption: Annotation = "", purpose: Annotation = "") -> dict:
        """Bind an approved private media reference after the person's confirmation."""
        async with session(ctx, "wiki_attachment_attach") as service:
            canonical = await service.attach(section_id, reference, caption, purpose, confirmed)
        return {"asset_id": canonical}

    async def wiki_attachment_detach(ctx: Context, section_id: Section, asset_id: Reference,
                                     confirmed: bool) -> dict:
        """Remove the section reference after confirmation. The source retains its original."""
        async with session(ctx, "wiki_attachment_detach") as service:
            await service.detach(section_id, asset_id, confirmed)
        return {"detached": True}

    async def wiki_photo_section(ctx: Context, owner_topic: TopicKey, confirmed: bool) -> dict:
        """Open or create the personal photo section on the server-verified owner's Wiki topic."""
        return await wiki_section_create(ctx, owner_topic, "Фото и визуальные референсы",
                                         personal=True, confirmed=confirmed)

    read = ToolAnnotations(readOnlyHint=True)
    server.tool(name="wiki_topic", annotations=read)(topic)
    for tool in (wiki_attachment_list, wiki_attachment_file):
        server.tool(annotations=read)(tool)
    for tool in (wiki_attachment_attach, wiki_attachment_detach, wiki_photo_section):
        server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False))(tool)
