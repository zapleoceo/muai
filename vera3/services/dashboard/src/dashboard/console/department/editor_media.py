"""Prepare the weekly edition through an operator-bound Telegram Hub client."""
from __future__ import annotations

import base64
import hashlib
import io
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from fastapi import HTTPException
from PIL import Image
from vera_shared.db import studio_state
from vera_shared.db.duet_media import CHUNK, PHOTO

from dashboard.console.department.editor_cover import Design, render
from dashboard.console.department.public_news import ICT, edition_end

Target = Literal["owner", "@aibeernhatrang"]
Call = Callable[..., Awaitable[dict[str, Any]]]


async def prepare(
    call: Call, *, target: Target, owner_id: int, channel_id: int, scheduled_at: datetime,
    cover: bytes, caption: str,
) -> dict[str, Any]:
    """Identity pins and original scheduled time come from the operator, never tool args."""
    if target not in ("owner", "@aibeernhatrang") or owner_id <= 0 or channel_id >= 0:
        raise HTTPException(403, "Адресат редактора не подтверждён")
    if scheduled_at.tzinfo is None or not caption.strip() or len(caption.encode("utf-16-le")) > 2048:
        raise HTTPException(422, "Проверьте время выпуска и длину подписи")
    if not 0 < len(cover) <= PHOTO:
        raise HTTPException(422, "Неверный размер файла обложки")
    try:
        with Image.open(io.BytesIO(cover), formats=["PNG", "JPEG"]) as image:
            if image.size != (1080, 1080) or getattr(image, "n_frames", 1) != 1:
                raise ValueError
            extension = "png" if image.format == "PNG" else "jpg"
            image.load()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "Нужна одна обложка 1080×1080") from exc
    chat = owner_id if target == "owner" else channel_id
    edition = edition_end(scheduled_at).date().isoformat()
    key = f"beer-ai:{edition}:{chat}"
    digest = hashlib.sha256(cover).hexdigest()
    parts = (len(cover) + CHUNK - 1) // CHUNK
    attachment = None
    for part in range(parts):
        uploaded = await call(
            "telegram_upload_part", chat_id=chat, filename=f"beer-ai-{edition}.{extension}",
            mode="photo", sha256=digest, part=part, parts=parts,
            content_base64=base64.b64encode(cover[part * CHUNK:(part + 1) * CHUNK]).decode(),
        )
        ident = uploaded.get("attachment_id")
        if (not isinstance(ident, str) or not re.fullmatch("[0-9a-f]{64}", ident)
                or (attachment is not None and attachment != ident)):
            raise HTTPException(502, "Хаб не подтвердил загрузку обложки")
        attachment = ident
    prepared = await call("telegram_send_prepare", chat_id=chat, request_id=key,
                          text=caption, attachment_id=attachment)
    pending = prepared.get("pending_id")
    if not isinstance(pending, str) or not pending:
        raise HTTPException(502, "Хаб не подтвердил подготовку сообщения")
    return await read_receipt(call, pending, edition, target)


async def read_receipt(call: Call, pending: str, edition: str, target: Target) -> dict:
    status = await call("telegram_send_status", pending_id=pending)
    result = {"pending_id": pending, "edition": edition, "target": target,
              "state": status.get("status", "unknown")}
    if result["state"] == "sent":
        message = status.get("message_id")
        if type(message) is not int or message <= 0:
            raise HTTPException(502, "Нет квитанции Telegram")
        result["message_id"] = message
    return result


async def queue(target: Target, edition: str, caption: str, request_id: str) -> dict:
    """Reserve a single immutable draft for an edition and approved destination."""
    if target not in ("owner", "@aibeernhatrang"):
        raise HTTPException(403, "Адресат редактора не подтверждён")
    if len(caption.encode("utf-16-le")) > 2048 or not caption.strip():
        raise HTTPException(422, "Подпись не помещается в сообщение с фото")
    key = f"{edition}:{target}"
    async with studio_state.atomic():
        old = await studio_state.find("editor_post", key)
        if old is None:
            if edition != edition_end(datetime.now(ICT)).date().isoformat():
                raise HTTPException(422, "Выпуск вне текущей недели")
            if not await studio_state.find("editor_cover", edition):
                raise HTTPException(409, "Сначала подготовьте обложку")
            await studio_state.put("editor_post", key, {"caption": caption, "state": "queued"})
        elif old["caption"] != caption:
            raise HTTPException(409, "Для этой недели уже подготовлен другой текст")
    return {"edition": edition, "target": target, "state": old["state"] if old else "queued"}


async def deliver(call: Call, *, edition: str, target: Target, owner_id: int, channel_id: int) -> dict:
    """Operator entry point. Read the immutable draft and persist a verified receipt."""
    key = f"{edition}:{target}"
    draft = await studio_state.find("editor_post", key)
    design = await studio_state.find("editor_cover", edition)
    if not draft or not design:
        raise HTTPException(404, "Выпуск не подготовлен")
    if draft.get("receipt"):
        return draft["receipt"]
    scheduled = datetime.fromisoformat(edition).replace(hour=11, tzinfo=ICT)
    image = render(edition, Design.model_validate({k: design[k] for k in Design.model_fields}))
    async def tracked(name: str, **args: Any) -> dict:
        if name != "telegram_send_prepare":
            return await call(name, **args)
        async with studio_state.atomic():
            current = await studio_state.find("editor_post", key)
            if current["state"] != "queued":
                raise HTTPException(409, "Доставка уже начата. Проверьте квитанцию")
            await studio_state.put("editor_post", key, {**current, "state": "unconfirmed"})
        prepared = await call(name, **args)
        pending = prepared.get("pending_id")
        if isinstance(pending, str) and pending:
            async with studio_state.atomic():
                await studio_state.put("editor_post", key, {**draft, "state": "prepared", "pending": pending})
        return prepared

    if draft.get("pending"):
        result = await read_receipt(call, draft["pending"], edition, target)
    elif draft["state"] == "unconfirmed":
        return {"edition": edition, "target": target, "state": "unconfirmed"}
    else:
        result = await prepare(tracked, target=target, owner_id=owner_id, channel_id=channel_id,
                               scheduled_at=scheduled, cover=image, caption=draft["caption"])
    if result["state"] == "sent":
        async with studio_state.atomic():
            await studio_state.put("editor_post", key, {**draft, "state": "sent", "receipt": result})
    return result
