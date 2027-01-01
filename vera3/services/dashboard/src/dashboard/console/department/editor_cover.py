"""One story cover per edition, drawn by the subscription image model of the Broker.

The tool only records the order. `step` runs in the Studio loop, so a restart continues the same Broker job.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from PIL import Image, ImageOps
from pydantic import Field, field_validator
from vera_shared.beer_ai import cadence, current_edition, edition_of, visible_problem
from vera_shared.db import beer_ai_delivery
from vera_shared.llm.agent_registry import prepare_payload
from vera_shared.llm.subscription_route import only_these
from vera_shared.text_limits import MAX_TEXT_CHARS

from dashboard.console import studio_broker
from dashboard.console.studio_team import state as st
from dashboard.console.studio_team.plans import Form

log = logging.getLogger(__name__)
KIND, IMAGE, REFERENCE = "editor_cover", "editor_image", "editor_reference"
SIDE = 1080
ATTEMPTS = 3
POLL, WAIT, PAUSE = 20, 60, 600  # seconds: a running job, a service that did not answer, a new drawing
TEMPORARY = (401, 403, 408, 429)
OPEN = ("queued", "sending", "running")
NO_MODEL = "У Брокера нет доступной подписочной модели с выводом изображений"
_ORDER = """$imagegen Generate exactly one real PNG image. Use the built-in image generation tool, do not draw it with code or SVG.
Square 1:1 cover of the BEER AI edition. A reader who sees only this picture must understand what the main news is about.
The main news: {story}
Show each of these literally, large and in focus, recognizable in a small preview: {anchors}
Scene: {scene}
If the scene departs from the news, follow the news. Never replace its subject with a metaphor, a generic office or a look-alike from another field: a video game is not a board game, software is not paper on a table. Photograph one moment of real life: a person using, making or facing the thing from the news, in the place where it happens. One subject dominates the frame, at most two devices.
A screen in the frame shows one simple full-screen image of the thing itself. No diagrams, arrows, icons, progress bars, windows, step-by-step panels or lines of code. Add no object that the news does not explain.
A photorealistic editorial photograph: natural light and skin, real proportions, no robots, no holograms, no stock hands, no third-party logos.
A short headline in the picture, spelled exactly like this: {headline}
No other readable text.
{people}"""
_PORTRAIT = "The attached pictures are approved references. Keep the real features of the person and things on them."
_NOBODY = "There are no approved references, so show no recognizable person. Someone seen from behind is fine."


def after(seconds: int) -> str:
    return (datetime.fromisoformat(st.clock()) + timedelta(seconds=seconds)).isoformat()


class Order(Form):
    """What the picture shows. The descriptions are the rules the editor sees."""

    story: Annotated[str, Field(min_length=20, max_length=MAX_TEXT_CHARS, description=(
        "Главная новость выпуска одним предложением: кто, что сделал и что изменилось"))]
    anchors: Annotated[list[Annotated[str, Field(min_length=3, max_length=MAX_TEXT_CHARS)]], Field(
        min_length=2, max_length=3, description=(
            "Конкретные видимые предметы или события из этой новости, по которым её узнают без подписи. "
            "Пример для новости о видеоиграх: игровой персонаж на экране ноутбука, а не настольная игра"))]
    scene: Annotated[str, Field(min_length=20, max_length=MAX_TEXT_CHARS, description=(
        "Один момент из жизни, как на репортажном фото: где это происходит, что человек делает с предметом новости, "
        "свет. Человек со спины или без узнаваемого лица. Не метафора, не общий рабочий стол, не монитор "
        "со схемой, окнами или этапами работы"))]
    headline: Annotated[str, Field(min_length=3, max_length=MAX_TEXT_CHARS, description=(
        "Короткий русский заголовок картинки по главной мысли готового текста. "
        "Пиши AI латиницей, не показывай адреса ссылок"))]

    @field_validator("headline")
    @classmethod
    def readable_headline(cls, value: str) -> str:
        if problem := visible_problem(value):
            raise ValueError(problem)
        return value


def _view(row: st.Row) -> st.Row:
    return {k: row[k] for k in ("edition", "state", "sha256", "error") if row.get(k)}


async def cover(story: str, anchors: list[str], scene: str, headline: str, scheduled_at: datetime,
                request_id: str) -> st.Row:
    """Order the cover of the planned edition. A repeat returns its state, a failed one may be ordered anew."""
    period, now = cadence(), datetime.fromisoformat(st.clock())
    edition = edition_of(scheduled_at, period)
    if period == "daily" and (not current_edition(edition, period, now) or await beer_ai_delivery.occupied(edition, now)):
        return {"edition": edition, "state": "skipped", "reason": "Выпуск просрочен или сегодня уже есть публикация"}
    order = {"story": story, "anchors": anchors, "scene": scene, "headline": headline}
    async with st.atomic():
        row = await st.find(KIND, edition)
        if row and row.get("cadence", "weekly") != period:
            return {"edition": edition, "state": "skipped", "reason": "Выпуск прежнего расписания не повторяется"}
        if row is None or row["state"] == "failed":
            row = await st.put(KIND, edition, {**order, "edition": edition, "cadence": period, "state": "queued", "at": st.clock(),
                                               "ticket": request_id, "attempt": 1})
        elif {key: row.get(key) for key in order} != order:
            raise HTTPException(409, "Для этого выпуска уже заказана другая обложка")
    return _view(row)


async def _move(seen: st.Row, state: str, **values: object) -> st.Row | None:
    """Compare-and-set after a network call."""
    async with st.atomic():
        row = await st.find(KIND, seen["edition"])
        if not row or any(row.get(k) != seen.get(k) for k in ("state", "ticket", "attempt")):
            return None
        log.info("BEER AI cover %s: %s", row["edition"], state)
        return await st.put(KIND, row["edition"], {**row, "error": None, "due": None, **values, "state": state})


async def _failed(row: st.Row, reason: str) -> None:
    if row["attempt"] < ATTEMPTS:
        await _move(row, "queued", attempt=row["attempt"] + 1, error=reason, due=after(PAUSE), request=None)
    else:
        await _move(row, "failed", error=reason, request=None)


def order_text(row: st.Row, *, portrait: bool) -> str:
    return _ORDER.format(story=row["story"], anchors="; ".join(row["anchors"]), scene=row["scene"],
                         headline=row["headline"], people=_PORTRAIT if portrait else _NOBODY)


async def _request(row: st.Row) -> tuple[st.Row, st.Row]:
    """The Broker request. Only the named subscription model may serve it, never an API key."""
    drawing = [m for m in await studio_broker.models()
               if m["eligible"] and m.get("owned_by") == "codex-sub" and "image" in (m.get("output_modalities") or ())]
    if not drawing:
        raise HTTPException(503, NO_MODEL)
    pictures = [r["image"] for r in await st.rows(REFERENCE)]
    seeing = [m for m in drawing if "image" in (m.get("modalities") or ())]
    model = (seeing if pictures and seeing else drawing)[0]
    pictures = pictures if seeing else []
    text = order_text(row, portrait=bool(pictures))
    content: Any = text if not pictures else [
        {"type": "text", "text": text}, *({"type": "image_url", "image_url": {"url": url}} for url in pictures)]
    payload = await prepare_payload("studio", {
        "messages": [{"role": "user", "content": content}], "model": model["id"], **only_these((model["id"],)),
        "workflow": "beer-ai-cover", "priority": "batch",
        "labels": {"source": studio_broker.SOURCE, "agent": "beer-ai-cover"}})
    return payload, {"capability": model["chat"]}


async def _submit(row: st.Row) -> None:
    """The exact request is saved first: after a lost reply the same one finds the same Broker job."""
    if row["state"] == "queued":
        request, target = await _request(row)
        if not (row := await _move(row, "sending", request=request, target=target)):
            return
    ticket = str(uuid5(NAMESPACE_URL, f"beer-ai-cover:{row['edition']}:{row['ticket']}:{row['attempt']}"))
    try:
        job = await studio_broker.post_job(row["request"], ticket, row["target"])
    except studio_broker.BrokerError as exc:
        if exc.status is None or exc.status >= 500 or exc.status in TEMPORARY:
            await _move(row, "sending", error=str(exc.detail), due=after(WAIT))
        else:
            await _failed(row, str(exc.detail))
        return
    await _move(row, "running", job=job["job_id"], request=None, due=after(POLL))


def _picture(job: st.Row) -> bytes:
    """The generated PNG as the 1080x1080 JPEG of the edition."""
    for file in job.get("files") or ():
        if not str(file.get("path")).endswith(".png") or file.get("skipped") or not file.get("content_b64"):
            continue
        data = base64.b64decode(file["content_b64"], validate=True)
        if hashlib.sha256(data).hexdigest() != file.get("sha256"):
            raise ValueError("damaged image")
        with Image.open(io.BytesIO(data), formats=["PNG"]) as image:
            fitted = ImageOps.fit(image.convert("RGB"), (SIDE, SIDE), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        fitted.save(out, format="JPEG", quality=90)
        return out.getvalue()
    raise ValueError("no image")


async def _collect(row: st.Row) -> None:
    job = await studio_broker.job(row["job"])
    if job.get("status") not in ("done", "error", "failed", "cancelled"):
        await _move(row, "running", due=after(POLL))
        return
    if job["status"] != "done":
        await _failed(row, f"Брокер не завершил обложку ({job.get('error_code') or job['status']})")
        return
    try:
        data = await asyncio.to_thread(_picture, job)
    except (OSError, ValueError, Image.DecompressionBombError):
        await _failed(row, "Модель не вернула изображение")
        return
    async with st.atomic():
        if await _move(row, "ready", sha256=hashlib.sha256(data).hexdigest()):
            await st.put(IMAGE, row["edition"], {"at": st.clock(), "jpeg": base64.b64encode(data).decode()})


async def step(row: st.Row) -> None:
    period = row.get("cadence", "weekly")
    if not current_edition(row["edition"], period, datetime.fromisoformat(st.clock())):
        await _move(row, "failed", error="Сутки выпуска прошли" if period == "daily" else "Неделя выпуска прошла", request=None)
        return
    if period == "daily" and row["state"] == "queued" and await beer_ai_delivery.occupied(
        row["edition"], datetime.fromisoformat(st.clock())
    ):
        await _move(row, "skipped", error="Сегодня уже есть публикация", request=None)
        return
    try:
        await (_collect(row) if row["state"] == "running" else _submit(row))
    except HTTPException as exc:
        if row["state"] == "running" and exc.status_code == 404:
            await _failed(row, "Брокер уже удалил запуск обложки")
        else:
            await _move(row, row["state"], error=str(exc.detail), due=after(WAIT))


async def image(edition: str) -> bytes | None:
    row = await st.find(IMAGE, edition)
    return base64.b64decode(row["jpeg"]) if row else None
