"""Hub Telegram staging. One immutable, encrypted part at a time. No path from the caller."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import unicodedata
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal

from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared import crypto
from vera_shared import telegram_duet as duet
from vera_shared.db.duet_grants import family_may_send
from vera_shared.db.duet_usage import Denied
from vera_shared.db.engine import get_session
from vera_shared.db.models_duet_pending import DuetUploadPart as Part
from vera_shared.db.models_room_oauth import RoomOAuthClient
from vera_shared.timeutil import utc_naive_now

CHUNK = 384 * 1024
DOCUMENT = 50 * 1024 * 1024
PHOTO = 10 * 1024 * 1024
PARTS = (DOCUMENT + CHUNK - 1) // CHUNK
STAGING = timedelta(hours=1)
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    chat_id: Annotated[int, Field(strict=True, ge=-(2**63), le=2**63 - 1)]
    filename: Annotated[str, Field(min_length=1, max_length=160)]
    mode: Literal["photo", "document"] = "document"
    sha256: Digest
    part: Annotated[int, Field(strict=True, ge=0, lt=PARTS)]
    parts: Annotated[int, Field(strict=True, ge=1, le=PARTS)]
    content_base64: Annotated[str, Field(min_length=1, max_length=4 * CHUNK // 3, repr=False)]

    @field_validator("filename")
    @classmethod
    def basename(cls, value: str) -> str:
        if (not value.strip(" .") or value != value.strip() or len(value.encode()) > 240
                or any(c in "/\\:" or unicodedata.category(c).startswith("C") for c in value)):
            raise ValueError("invalid_filename")
        return value


def _mac(*args: Any) -> str:
    secret = os.environ.get("DUET_APPROVAL_SECRET")
    if not secret:
        raise Denied(503, "owner_approval_unconfigured")
    return hmac.new(secret.encode(), json.dumps(args, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()


def _key(family: str, chat: int, attachment_id: str) -> str:
    return _mac("upload", family, chat, attachment_id)


def attachment_id(filename: str, mode: str, sha256: str) -> str:
    return _mac("attachment", filename, mode, sha256)


def _id(data: dict) -> str:
    return attachment_id(data["filename"], data["mode"], data["sha256"])


def _decode(content: str) -> bytes:
    try:
        data = base64.b64decode(content, validate=True)
    except ValueError:
        raise Denied(422, "invalid_attachment") from None
    if not data or len(data) > CHUNK:
        raise Denied(422, "invalid_attachment")
    return data


def _open(row: Part) -> tuple[dict, bytes]:
    try:
        secret = _mac("part", row.upload_key, row.part)
        data = json.loads(crypto.decrypt(row.sealed, secret=secret))
        body = _decode(data.pop("content_base64"))
        return data, body
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise Denied(409, "attachment_invalid") from None


async def clean(db: AsyncSession) -> None:
    await db.execute(delete(Part).where(Part.expires_at <= utc_naive_now()))


async def put(args: Upload, family: str) -> dict:
    data = _decode(args.content_base64)
    limit = PHOTO if args.mode == "photo" else DOCUMENT
    if (args.part >= args.parts or (args.part + 1 < args.parts and len(data) != CHUNK)
            or (args.parts - 1) * CHUNK + 1 > limit or args.part * CHUNK + len(data) > limit):
        raise Denied(422, "invalid_part_or_size")
    meta = args.model_dump(exclude={"content_base64", "chat_id", "part"})
    ident = _id(meta)
    key = _key(family, args.chat_id, ident)
    async with get_session() as db:
        # Same lock as the connector quota. No read-then-overwrite race across workers.
        client = RoomOAuthClient.client_id
        await db.execute(update(RoomOAuthClient).where(client == duet.pinned_client()).values(client_id=client))
        if not await family_may_send(db, family):
            raise Denied(403, "grant_changed")
        await clean(db)
        first = await db.get(Part, (key, 0))
        if first and (first.pending_id or _open(first)[0] != meta):
            raise Denied(409, "attachment_in_use")
        existing = await db.get(Part, (key, args.part))
        if existing:
            if _open(existing) != (meta, data):
                raise Denied(409, "part_conflict")
        else:
            previous = await db.scalar(select(func.count()).where(Part.upload_key == key))
            if previous != args.part:
                raise Denied(409, "part_out_of_order")
            sealed = crypto.encrypt(json.dumps({**meta, "content_base64": args.content_base64}),
                                    secret=_mac("part", key, args.part))
            used, count = (await db.execute(select(func.sum(Part.stored_bytes), func.count(Part.part)))).one()
            if (used or 0) + len(sealed) > int(os.getenv("TELEGRAM_UPLOAD_STORAGE_MIB", "256")) * 1024**2 or count >= 4096:
                raise Denied(429, "upload_storage_full")
            db.add(Part(upload_key=key, part=args.part, sealed=sealed, stored_bytes=len(sealed),
                        expires_at=first.expires_at if first else utc_naive_now() + STAGING))
    return {"attachment_id": ident, "part": args.part, "parts": args.parts,
            "next_part": args.part + 1 if args.part + 1 < args.parts else None}


async def bind(db: AsyncSession, family: str, chat: int, ident: str, pending_id: str, expires: datetime) -> None:
    key = _key(family, chat, ident)
    result = await db.execute(update(Part).where(
        Part.upload_key == key, Part.pending_id.is_(None), Part.expires_at > utc_naive_now()
    ).values(pending_id=pending_id, expires_at=expires + timedelta(minutes=10)))
    if not result.rowcount:
        raise Denied(409, "attachment_in_use")


async def release(db: AsyncSession, pending_id: str) -> None:
    await db.execute(delete(Part).where(Part.pending_id == pending_id))


async def inspect(family: str, chat: int, ident: str, pending_id: str | None = None, *,
                  path: Path | None = None, part: int | None = None) -> dict:
    """Verify all bytes before a preview/send. Stream ciphertext, keep only one clear chunk in memory."""
    key = _key(family, chat, ident)
    digest = hashlib.sha256()
    size = count = 0
    head = b""
    meta = {}
    async with get_session() as db:
        if not await family_may_send(db, family):
            raise Denied(403, "grant_changed")
        query = select(Part).where(Part.upload_key == key, Part.pending_id == pending_id,
                                   Part.expires_at > utc_naive_now())
        if part is not None:
            query = query.where(Part.part == part)
        stream = await db.stream_scalars(query.order_by(Part.part).execution_options(yield_per=1))
        async for row in stream:
            info, data = _open(row)
            if _id(info) != ident or (meta and info != meta):
                raise Denied(409, "attachment_invalid")
            if part is not None:
                return {**info, "content_base64": base64.b64encode(data).decode(), "part": part,
                        "next_part": part + 1 if part + 1 < info["parts"] else None}
            if row.part != count:
                raise Denied(409, "attachment_incomplete")
            if not count:
                head = data[:8]
            meta = info
            count += 1
            size += len(data)
            digest.update(data)
            if path:
                with path.open("ab") as file:
                    file.write(data)
    if not count or count != meta["parts"]:
        raise Denied(409, "attachment_incomplete")
    if digest.hexdigest() != meta["sha256"]:
        raise Denied(409, "attachment_hash_mismatch")
    if meta["mode"] == "photo" and not head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
        raise Denied(422, "use_document_for_this_format")
    return {**meta, "bytes": size}


@asynccontextmanager
async def materialize(item: Any) -> AsyncIterator[tuple[Path, dict]]:
    async with asyncio.timeout(90):
        root = Path("/run/vera-uploads")  # private tmpfs in the two Telegram containers
        with TemporaryDirectory(prefix="vera-upload-", dir=root if root.is_dir() else None) as directory:
            path = Path(directory) / "content"
            meta = await inspect(item.grant_family, item.chat_id, item.attachment_id, item.id, path=path)
            yield path, meta
