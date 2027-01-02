"""One BEER AI post per edition and destination, delivered through the Hub's Telegram tools.

`queue` is the tool of the editor. `advance` is the runtime handler in the Studio loop.
queued -> preparing -> prepared -> sent, or failed (nothing was sent), or unconfirmed (a person checks the chat).
"""
from __future__ import annotations

import base64
import hashlib
import logging
import os
from datetime import datetime
from typing import Literal

import httpx
from fastapi import HTTPException
from vera_shared.beer_ai import (
    POST_KIND,
    cadence,
    caption_problem,
    current_edition,
    edition_of,
    photo_name,
    post_key,
    post_request_id,
)
from vera_shared.db import beer_ai_delivery
from vera_shared.db.duet_media import CHUNK

from dashboard.console.department import editor_cover, editor_hub
from dashboard.console.department.editor_cover import POLL, WAIT, after
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
Target = Literal["owner", "@aibeernhatrang"]
KIND = POST_KIND
OPEN = ("queued", "preparing", "prepared")
NOT_SENT = ("cancelled", "expired", "rejected", "failed", "revoked")


def check_caption(caption: str) -> None:
    if problem := caption_problem(caption):
        raise HTTPException(422, problem)


def _view(row: st.Row) -> st.Row:
    return {k: row[k] for k in ("edition", "target", "state", "receipt", "error") if row.get(k)}


async def queue(target: Target, caption: str, scheduled_at: datetime, request_id: str) -> st.Row:
    """Reserve the only post of the planned edition for this destination. A repeat returns its state."""
    period, now = cadence(), datetime.fromisoformat(st.clock())
    edition = edition_of(scheduled_at, period)
    if period == "daily" and not current_edition(edition, period, now):
        return {"edition": edition, "target": target, "state": "skipped", "reason": "Сутки выпуска прошли"}
    key = post_key(edition, target)
    async with st.atomic():
        row = await st.find(KIND, key)
        if row and row.get("cadence", "weekly") != period:
            return {"edition": edition, "target": target, "state": "skipped", "reason": "Выпуск прежнего расписания не повторяется"}
        if row is None:
            check_caption(caption)
            if period == "daily" and target != "owner":
                prior = await st.rows(KIND, limit=30)
                if await beer_ai_delivery.occupied(edition, now) or any(
                    p.get("target") == target and p.get("caption") == caption and
                    p.get("state") in ("sent", "unconfirmed", "preparing", "prepared") for p in prior
                ):
                    row = await st.put(KIND, key, {"edition": edition, "cadence": period, "target": target,
                                                  "caption": caption, "state": "skipped", "at": st.clock(),
                                                  "error": "Сегодня уже есть публикация или этот текст уже отправлялся"})
                    return _view(row)
            cover = await st.find(editor_cover.KIND, edition)
            if not cover or cover.get("cadence", "weekly") != period:
                raise HTTPException(409, "Сначала закажите обложку")
            row = await st.put(KIND, key, {"edition": edition, "cadence": period, "target": target, "caption": caption,
                                           "state": "queued", "at": st.clock(), "request": request_id})
        elif row["caption"] != caption:
            raise HTTPException(409, "Для этого выпуска уже подготовлен другой текст")
    return _view(row)


def _chat(target: Target) -> int:
    """The two destinations. Their numeric ids come from the deployment, never from the agent."""
    name = "OWNER_TELEGRAM_ID" if target == "owner" else "BEER_AI_CHANNEL_ID"
    try:
        chat = int(os.getenv(name, ""))
    except ValueError:
        chat = 0
    if chat == 0 or (chat > 0) != (target == "owner"):
        raise editor_hub.Refused(f"не задан {name}")
    return chat


async def _move(seen: st.Row, state: str, **values: object) -> st.Row | None:
    """Compare-and-set after a network call. The journal has no text of the post."""
    async with st.atomic():
        row = await st.find(KIND, seen["id"])
        if not row or row["state"] != seen["state"]:
            return None
        if state != row["state"]:
            log.info("BEER AI post %s: %s", row["id"], state)
        return await st.put(KIND, row["id"], {**row, "error": None, "due": None, **values, "state": state})


async def _upload(chat: int, edition: str, cover: bytes) -> str:
    parts = -(-len(cover) // CHUNK)
    for part in range(parts):
        staged = await editor_hub.call(
            "telegram_upload_part", chat_id=chat, filename=photo_name(edition), mode="photo",
            sha256=hashlib.sha256(cover).hexdigest(), part=part, parts=parts,
            content_base64=base64.b64encode(cover[part * CHUNK:(part + 1) * CHUNK]).decode())
    return staged["attachment_id"]


async def _prepare(row: st.Row) -> None:
    """The Hub returns the first send for a repeated request_id, so a lost reply never makes a second post."""
    fresh, chat = row["state"] == "queued", _chat(row["target"])
    if fresh and row.get("cadence") == "daily" and row["target"] != "owner" and await beer_ai_delivery.occupied(
        row["edition"], datetime.fromisoformat(st.clock())
    ):
        await _move(row, "skipped", error="Сегодня уже есть публикация")
        return
    if fresh:
        cover = await editor_cover.image(row["edition"])
        if cover is None:
            await _move(row, "queued", error="Обложка ещё не готова", due=after(POLL))
            return
        attachment = await _upload(chat, row["edition"], cover)
        if not (row := await _move(row, "preparing", attachment=attachment, sha256=hashlib.sha256(cover).hexdigest())):
            return
    try:
        sent = await editor_hub.call("telegram_send_prepare", chat_id=chat, text=row["caption"],
                                     attachment_id=row["attachment"], request_id=post_request_id(row["edition"], chat))
    except editor_hub.Refused as exc:
        # After a lost reply a refusal does not tell whether the first request had been accepted.
        await _move(row, "queued" if fresh else "unconfirmed", error=str(exc.detail), due=after(WAIT))
        return
    await _move(row, "prepared", pending=sent["pending_id"], due=after(POLL))


async def _receipt(row: st.Row) -> None:
    status = await editor_hub.call("telegram_send_status", pending_id=row["pending"])
    state, message = status.get("status"), status.get("message_id")
    if state == "sent" and type(message) is int and message > 0:
        await _move(row, "sent", receipt={"message_id": message, "photo_sha256": row["sha256"],
                                          "text_sha256": hashlib.sha256(row["caption"].encode()).hexdigest(),
                                          "confirmed": st.clock()})
    elif state in NOT_SENT:
        await _move(row, "failed", error=f"Telegram: {state}")
    elif state in ("sent", "unknown"):
        await _move(row, "unconfirmed", error="Нет квитанции Telegram. Проверьте чат, повтора не будет")
    else:
        await _move(row, "prepared", delivery=state, due=after(WAIT))


async def step(row: st.Row) -> None:
    period = row.get("cadence", "weekly")
    if not current_edition(row["edition"], period, datetime.fromisoformat(st.clock())):
        # A prepared send may already have happened. The receipt is read-only, so it may
        # still be recovered outside the slot; never prepare an expired edition again.
        if row["state"] == "prepared" and period == "daily":
            try:
                await _receipt(row)
                if (current := await st.find(KIND, row["id"])) and current["state"] == "prepared":
                    await _move(current, "unconfirmed", error="Сутки выпуска прошли, нет квитанции")
            except (HTTPException, httpx.HTTPError, KeyError):
                await _move(row, "unconfirmed", error="Сутки выпуска прошли, нет квитанции")
            return
        await _move(row, "failed" if row["state"] == "queued" else "unconfirmed",
                    error="Сутки выпуска прошли" if period == "daily" else "Неделя выпуска прошла")
        return
    try:
        await (_receipt(row) if row["state"] == "prepared" else _prepare(row))
    except (HTTPException, httpx.HTTPError, KeyError) as exc:
        reason = str(exc.detail) if isinstance(exc, HTTPException) else "Хаб не подтвердил операцию"
        if current := await st.find(KIND, row["id"]):
            await _move(current, current["state"], error=reason, due=after(WAIT))


async def advance() -> None:
    """Continue open covers and posts. One that fails does not hold the others."""
    for kind, states, run in ((editor_cover.KIND, editor_cover.OPEN, editor_cover.step), (KIND, OPEN, step)):
        for row in await st.rows(kind, states=states):
            if (row.get("due") or "") > st.clock():
                continue
            try:
                await run(row)
            except Exception as exc:
                log.warning("BEER AI %s %s: %s", kind, row["id"], type(exc).__name__)
