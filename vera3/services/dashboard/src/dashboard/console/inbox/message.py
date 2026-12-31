"""Private on-demand content for one visible personal inbox event."""
from __future__ import annotations

import asyncio
from urllib.parse import quote

import httpx
from cryptography.fernet import InvalidToken
from fastapi import HTTPException, Request, Response
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox import media_source as media
from vera_shared.inbox.read_policy import (
    CHANNELS,
    NAMES,
    SYSTEM,
    Row,
    channel,
    names_work,
    visible,
    work_source,
)
from vera_shared.ingest.event_text import describe, parse_content
from vera_shared.office.mail_intake import trust
from vera_shared.office.mail_intake.ci_mail import failure_repo
from vera_shared.room import privacy

from dashboard.console import whatsapp
from dashboard.console.inbox import ci_journal, mail_parts

_MISSING = "Сообщение недоступно"
_UNAVAILABLE = "Не удалось получить вложения из источника"


async def _event(request: Request, event_id: int, *, proof_only: bool = False) -> Row:
    if request.headers.get("sec-fetch-site") not in (None, "same-origin", "none"):
        raise HTTPException(403, _MISSING)
    if not 0 < event_id < 2**63:
        raise HTTPException(404, _MISSING)
    rows = await repo.events(ident=event_id, sources=("gmail",) if proof_only else CHANNELS + SYSTEM,
                             detail=not proof_only, text=not proof_only)
    # A decided input stays readable whatever its text names: an alarm about IT STEP links to it.
    if (not rows or not visible(rows[0]) or work_source(rows[0], await repo.work_chats())
            or not rows[0].get("receipt") and names_work(rows[0])):
        raise HTTPException(404, _MISSING)
    return rows[0]


async def read_files(row: Row, index: int | None = None) -> tuple[list[media.File], bytes | None]:
    try:
        async with asyncio.timeout(12 if index is None else 60), media.READ_SLOTS:
            if row["source"] == "telegram":
                return await media.telegram(row, index)
            if row["source"] == "gmail":
                return await mail_parts.gmail(row, index)
            meta = row.get("meta") or {}
            if row["source"] == "whatsapp" and meta.get("server_media") is True:
                item = media.describe(meta["media_meta"])
                if item.problem:
                    return [item], None
                try:
                    if not await whatsapp.active(str(meta.get("whatsapp_slot") or "primary")):
                        raise whatsapp.Revoked
                    if index != 0:
                        return [item], None
                    data = await whatsapp.download(row["source_event_id"], row["account"], media.MAX_BYTES)
                except whatsapp.Revoked:
                    item.problem = whatsapp.REVOKED
                    return [item], None
                return [item], data
            return media.stored(row, index)
    except (httpx.HTTPError, InvalidToken, TimeoutError, KeyError, TypeError, ValueError,
            AttributeError, RecursionError):
        raise media.Unavailable from None


async def detail(request: Request, event_id: int, ci_proof: bool = False,
                 expected_ci_key: str | None = None) -> dict:
    if ci_proof:
        row = await _event(request, event_id, proof_only=True)
        meta = row.get("meta") or {}
        repository = failure_repo(meta.get("from"), meta.get("subject"))
        if not repository or repository not in trust.office_repos() or not trust.trusted_mailbox(row.get("account")):
            raise HTTPException(404, _MISSING)
        try:
            return await ci_journal.for_event(event_id, repository, expected_ci_key)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    if expected_ci_key is not None:
        raise HTTPException(422, "Ключ CI допустим только в режиме ci_proof")
    row = await _event(request, event_id)
    problem = ""
    try:
        files, _ = await read_files(row)
    except media.Unavailable:
        files, _ = media.stored(row, None)
        problem = _UNAVAILABLE
    source = NAMES[channel(row["source"])]
    if row["source"] in {"telegram", "whatsapp"}:
        source += " · " + media.display(str((row["meta"] or {}).get(row["source"] + "_label") or "Основной")[:40])
    text = media.display(row["content"] or "")
    parsed = parse_content(text)
    line = describe(parsed, row["meta"] or {})
    return {"sender": media.display(line.who)[:160], "subject": line.subject,
            "body": parsed.body if parsed.headers else None,
            "source": source, "at": row["at"].isoformat() + "Z",
            "text": text,
            "transcript": media.display(row["transcript_text"] or ""),
            "attachments": [file.public() for file in files], "problem": problem,
            "personal": not await privacy.event_open(event_id)}


def _image(data: bytes, mime: str) -> bool:
    return ((mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff"))
            or (mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
            or (mime == "image/gif" and data.startswith((b"GIF87a", b"GIF89a")))
            or (mime == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"))


def file_response(name: str, mime: str, data: bytes) -> Response:
    """A private file for the browser: only a verified image opens in place, everything else is downloaded."""
    image = _image(data, mime)
    if mime in media.IMAGES and not image:
        raise HTTPException(415, "Неверный формат изображения")
    disposition = "inline" if image else "attachment"
    return Response(data, media_type=mime if image else "application/octet-stream", headers={
        "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(name, safe='')}",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
    })


async def attachment(request: Request, event_id: int, index: int) -> Response:
    row = await _event(request, event_id)
    if index < 0:
        raise HTTPException(404, "Вложение недоступно")
    try:
        files, data = await read_files(row, index)
    except media.Unavailable:
        raise HTTPException(502, _UNAVAILABLE) from None
    if index < len(files) and files[index].problem == whatsapp.REVOKED:
        raise HTTPException(410, whatsapp.REVOKED)
    if not data or index >= len(files) or files[index].problem:
        raise HTTPException(404, "Вложение недоступно")
    return file_response(files[index].name, files[index].mime, data)
