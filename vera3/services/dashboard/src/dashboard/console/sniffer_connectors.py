"""Narrow service endpoint for the Sniffer bot. Browser credentials never grant access."""
from __future__ import annotations

import os
import secrets

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from vera_shared.hub import agent_tools

SUBJECT = "tool:sniffer:sniffer"


async def _service(request: Request) -> None:
    key = os.getenv("SNIFFER_CONNECTOR_KEY", "").strip()
    auth = request.headers.getlist("authorization")
    if len(key) < 32 or len(auth) != 1 or not secrets.compare_digest(auth[0].encode(), f"Bearer {key}".encode()):
        raise HTTPException(401, "Unauthorized")


router = APIRouter(prefix="/console/api/sniffer-connectors", dependencies=[Depends(_service)],
                   include_in_schema=False)


class _List(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Call(_List):
    name: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    arguments: dict


async def _parse(request: Request, kind: type[_List]) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 16384:
            raise HTTPException(413, "Too large")
        raw.extend(chunk)
    try:
        return kind.model_validate_json(raw).model_dump()
    except ValueError:
        raise HTTPException(422, "Invalid request") from None


@router.post("/tools")
async def tools(request: Request) -> dict:
    await _parse(request, _List)
    return {"tools": await agent_tools.list_tools(SUBJECT)}


@router.post("/call")
async def call(request: Request) -> dict:
    # Hub re-evaluates live grants, enabled status and read policy for this exact subject.
    return await agent_tools.call_tool(SUBJECT, **await _parse(request, _Call))
