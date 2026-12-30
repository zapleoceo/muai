"""Scoped delivery endpoints for the two official torrent catalogs."""
from __future__ import annotations

import os
import re
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from gateway import nas_queue_repo as repo
from gateway.auth import _bearer_matches

router = APIRouter(prefix="/v1/nas-queue")
OFFICIAL = re.compile(
    r"https://(?:releases\.ubuntu\.com/(\d{2}\.\d{2})/ubuntu-\1(?:\.\d+)?"
    r"-live-server-amd64\.iso|cdimage\.debian\.org/debian-cd/current/amd64/bt-cd/"
    r"debian-\d+(?:\.\d+)*-amd64-netinst\.iso)\.torrent", re.ASCII
)


def authorize(role: str, authorization: str | None) -> None:
    token = os.environ.get(f"NAS_QUEUE_{role}_TOKEN", "")
    if not token:
        raise HTTPException(503, "queue credential unavailable")
    if not _bearer_matches(authorization, token):
        raise HTTPException(401, "invalid queue credential")


class Reference(BaseModel):
    torrent_url: str


class Receipt(BaseModel):
    error: Literal["publisher_rejected", "publication_uncertain", "ds_unavailable"] | None


@router.post("/jobs")
async def submit(body: Reference, authorization: str | None = Header(None)) -> dict:
    authorize("PRODUCER", authorization)
    url = body.torrent_url
    if url.startswith("magnet:"):
        match = re.fullmatch(r"magnet:\?xt=urn:btih:([0-9a-f]{40})", url)
        approved = os.environ.get("NAS_QUEUE_OFFICIAL_BTIH", "").split()
        if match and match[1] in approved:
            return await repo.enqueue(url)
    if not OFFICIAL.fullmatch(url):
        raise HTTPException(422, "official torrent required; official magnet unavailable")
    return await repo.enqueue(body.torrent_url)


@router.get("/jobs/{job_id}")
async def inspect(job_id: int, authorization: str | None = Header(None)) -> dict:
    authorize("PRODUCER", authorization)
    result = await repo.status(job_id)
    if result is None:
        raise HTTPException(404, "unknown job")
    return result


@router.get("/next")
async def pull(authorization: str | None = Header(None)) -> dict | None:
    authorize("WORKER", authorization)
    return await repo.pending()


@router.post("/jobs/{job_id}/receipt")
async def receipt(job_id: int, body: Receipt, authorization: str | None = Header(None)) -> dict:
    authorize("WORKER", authorization)
    result = await repo.finish(job_id, body.error)
    if result is None:
        raise HTTPException(409, "unknown job or conflicting receipt")
    return result
