"""Recognition side of media-worker: download, vision (broker), audio ASR.

Vision and whisper both go through the BROKER (aib.zapleo.com) like every
other LLM call — no provider keys live here. Whisper is hosted broker-side
(2026-07-18); the local asr-local experiment was removed the same day.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
from collections.abc import Awaitable, Callable

import httpx
from vera_shared.llm.agent_registry import get_agent
from vera_shared.llm.broker_errors import BrokerJobCancelled, BrokerJobErrored
from vera_shared.llm.client import LLMCallFailed, LLMJobPending, chat_async
from vera_shared.llm.queue_route import MEDIA_VISION_QUEUE
from vera_shared.llm.templates_core import TEMPLATES
from vera_shared.redact_cut import mask_then_cut

from media_worker.repository import LeaseLost, _keep_job, _submit_key
from media_worker.whatsapp import download as download_whatsapp

log = logging.getLogger("media-worker")

TELEGRAM_TOOLS_URL = os.environ.get("TELEGRAM_TOOLS_URL", "http://ingestor-telegram:8000")
INTERNAL_SECRET = os.environ["INTERNAL_SECRET"]
BROKER_URL = os.environ.get("BROKER_URL", "").rstrip("/")
BROKER_PROJECT_KEY = os.environ.get("BROKER_PROJECT_KEY", "")
_MAX_AUDIO_BYTES = 25 * 1024 * 1024   # Whisper limit, mirror broker's guard

# Сколько ждать ответа брокера на ОДНО фото. Дефолта клиента (120с) не хватает:
# пока бесплатный ключ занят, джоба ждёт в очереди брокера. Брошенная джоба хуже
# долгой: работа сгорает, а фото уходит в ретрай и через три круга деградирует.
# 900с подобраны в сентябре 2026 под локальную модель брокера, её убрали
# 23.12.2026 (AIbroker #327), новый потолок не замеряли. Лиз на claim
# (MEDIA_LEASE_MIN) короче: пока фото в работе, бронь продлевается.
VISION_DEADLINE_S = float(os.environ.get("MEDIA_VISION_DEADLINE_S", "900"))
_EMPTY_TRANSCRIPT = "(тишина/неразборчиво)"


async def warm_entity_cache(attempts: int = 30, delay_s: float = 10.0) -> bool:
    """Prime Telethon's entity cache in the ingestor before downloads.

    A fresh session resolves rare peers only after seeing them once —
    /media/download on such a peer fails with "Could not find the input
    entity". One list_dialogs pass inside the ingestor process fills the
    cache. Best-effort with retries because the ingestor may still be
    booting when the worker starts.
    """
    for attempt in range(1, attempts + 1):
        try:
            async with httpx.AsyncClient(timeout=120) as c:
                r = await c.post(
                    f"{TELEGRAM_TOOLS_URL}/tools/list_dialogs",
                    json={"limit": 200},
                    headers={"X-Internal-Secret": INTERNAL_SECRET},
                )
            if r.status_code < 400:
                log.info("entity cache warmed: %s dialogs", r.json().get("count"))
                return True
            log.warning("warm-up try %s: HTTP %s", attempt, r.status_code)
        except httpx.HTTPError as e:
            log.warning("warm-up try %s: %s", attempt, e)
        if attempt < attempts:
            await asyncio.sleep(delay_s)
    log.warning("entity cache warm-up failed after %s tries — continuing", attempts)
    return False


async def _download(chat_id: int, msg_id: int, slot: str = "primary") -> tuple[bytes | None, str | None, str | None]:
    """Returns (bytes, mime, error)."""
    async with httpx.AsyncClient(timeout=60) as c:
        r = await c.post(
            f"{TELEGRAM_TOOLS_URL}/media/download",
            json={"chat_id": chat_id, "msg_id": msg_id, **({"telegram_slot": slot} if slot != "primary" else {})},
            headers={"X-Internal-Secret": INTERNAL_SECRET},
        )
    if r.status_code >= 400:
        return None, None, f"HTTP {r.status_code}: {mask_then_cut(r.text, 200)}"
    data = r.json()
    if "error" in data:
        return None, None, data["error"]
    return base64.b64decode(data["b64"]), data.get("mime"), None


async def _fetch(row: dict) -> tuple[bytes | None, str | None, str | None]:
    """The file of the event from the receiver of its source: (bytes, mime, error)."""
    meta = row["metadata"] or {}
    if row.get("source") == "whatsapp":
        try:
            data = await download_whatsapp(row["source_event_id"], row["account"])
        except httpx.HTTPStatusError as e:
            return None, None, f"HTTP {e.response.status_code}"
        except ValueError as e:
            return None, None, str(e)
        return data, (meta.get("media_meta") or {}).get("mime"), None
    slot = meta.get("telegram_slot", "primary")
    if slot == "primary":
        return await _download(meta["chat_id"], meta["msg_id"])
    return await _download(meta["chat_id"], meta["msg_id"], slot)


_VISION_PROMPT = TEMPLATES["media-vision"]


def _broker_headers() -> dict[str, str]:
    if not (BROKER_URL and BROKER_PROJECT_KEY):
        raise RuntimeError("BROKER_URL/BROKER_PROJECT_KEY not set")
    return {"X-Project-Key": BROKER_PROJECT_KEY}


class PhotoJobEnded(RuntimeError):
    """The broker job is over without a text: only a new job can help."""


async def _recognize_photo(image_b64: str, mime: str, event_id: int | None = None,
                           resume_job_id: int | str | None = None,
                           on_submitted: Callable[[int | str, str], Awaitable[None]] | None = None,
                           idempotency_key: str | None = None) -> str:
    """Vision via broker — async job (submit+poll /v1/jobs), multimodal content.
    Routed through the shared client so it's covered by usage_log mirroring
    like every other capability (vision calls used to bypass it entirely).
    `resume_job_id` — джоба прошлой попытки, которую брокер ещё считал, когда
    мы сдались по дедлайну: возвращаемся за ней. LLMJobPending пробрасывается
    как есть — в нём job_id для следующей попытки."""
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": _VISION_PROMPT},
            {"type": "image_url", "image_url": {
                "url": f"data:{mime or 'image/jpeg'};base64,{image_b64}"}},
        ],
    }]
    try:
        txt, _meta = await chat_async(
            messages=messages, capability="vision", queue=MEDIA_VISION_QUEUE, max_tokens=400,
            temperature=0.1, workflow="media_vision", agent="media-vision", event_id=event_id,
            poll_deadline_s=VISION_DEADLINE_S, resume_job_id=resume_job_id,
            long_poll=True,  # the dispatcher waits for this text
            on_submitted=on_submitted, idempotency_key=idempotency_key,
        )
    except LLMJobPending:
        raise
    except LLMCallFailed as e:
        ended = isinstance(e.__cause__, (BrokerJobErrored, BrokerJobCancelled))
        raise (PhotoJobEnded if ended else RuntimeError)(f"broker vision: {e}") from e
    txt = txt.strip()
    if not txt:
        raise PhotoJobEnded("broker vision returned empty text")
    return txt


async def _recognize_audio(audio_bytes: bytes, mime: str) -> str:
    """Whisper via broker /v1/transcribe (multipart upload)."""
    if len(audio_bytes) > _MAX_AUDIO_BYTES:
        raise RuntimeError(f"http 413: audio > {_MAX_AUDIO_BYTES // (1024 * 1024)}MB")
    suffix = ".ogg" if "ogg" in (mime or "") else ".mp3"
    files = {"file": (f"audio{suffix}", audio_bytes, mime or "audio/ogg")}
    entry = await get_agent("media_transcribe", runtime=True)
    headers = {**_broker_headers(), "X-Agent-Id": entry["id"], "X-Prompt-Version": str(entry["version"])}
    fields = {"context": "Голосовое вложение Веры, один аудиофайл.",
              "task": "Распознай речь в приложенном аудио.", "prompt": entry["prompt"]}
    async with httpx.AsyncClient(timeout=120) as c:
        r = await c.post(
            f"{BROKER_URL}/v1/transcribe", params={"workflow": "media_voice"},
            files=files, data=fields, headers=headers,
        )
    if r.status_code >= 400:
        raise RuntimeError(f"broker whisper HTTP {r.status_code}: {mask_then_cut(r.text, 200)}")
    return (r.json().get("text") or "").strip() or _EMPTY_TRANSCRIPT


def _job_notes(meta: dict) -> dict:
    """The broker job of the earlier attempts: with it the next one takes the same answer."""
    return {k: meta[k] for k in ("media_job_id", "media_submit_key") if k in meta}


async def _process_one(row: dict) -> tuple[str, dict, str | None]:
    """Returns (new_text_segment, extra_metadata, error)."""
    meta = row["metadata"] or {}
    whatsapp = row.get("source") == "whatsapp"   # its receiver finds the file by the id of the event
    kind = meta.get("media_kind")
    if not kind or not (whatsapp or meta.get("chat_id") and meta.get("msg_id")):
        return "", {}, "missing chat_id/msg_id/media_kind in metadata"

    # Until the job is known to be over, the next attempt needs its id and key, or it would pay for a second one.
    unsettled = _job_notes(meta)
    raw, mime, err = await _fetch(row)
    if err:
        return "", unsettled, f"download: {err}"

    if kind in {"photo", "image", "sticker"}:
        async def keep(job_id: int | str, _version: str) -> None:
            unsettled["media_job_id"] = job_id
            await _keep_job(row, job_id)

        try:
            unsettled["media_submit_key"] = key = await _submit_key(row)
            txt = await _recognize_photo(base64.b64encode(raw).decode("ascii"),
                                         mime or "image/jpeg", event_id=row.get("id"),
                                         resume_job_id=meta.get("media_job_id"), on_submitted=keep,
                                         idempotency_key=key)
        except LLMJobPending as e:
            # Брокер ещё считает — запоминаем джобу, следующая попытка
            # вернётся за результатом, а не отправит фото заново.
            return "", {**unsettled, "media_job_id": e.job_id}, f"vision: {e}"
        except LeaseLost:
            raise
        except PhotoJobEnded as e:
            return "", {}, f"vision: {e}"
        except Exception as e:
            return "", unsettled, f"vision: {e}"
        label = "recognized sticker" if kind == "sticker" else "recognized photo"
        # Метка успеха и у фото, не только у голосовых: по ней доливка
        # (media_requeue.top_up) отличает провал от сделанного, а замер остатка
        # (measure) считает прогресс. Без неё распознанное фото навсегда
        # оставалось «не сделанным» — 12.09.2026 сайт показывал 20 612 при
        # настоящих 10 517.
        # media_text: the one-off run of WhatsApp media skips what the queue has read.
        done = {"media_recognition": "ok_broker", **({"media_text": "ok"} if whatsapp else {})}
        return f"\n--- {label} ---\n{txt}", done, None

    if kind in {"voice", "audio"}:
        try:
            txt = await _recognize_audio(raw, mime or "audio/ogg")
        except Exception as e:
            return "", {}, f"whisper: {e}"
        label = "voice transcription" if kind == "voice" else "audio transcription"
        return f"\n--- {label} ---\n{txt}", {"media_recognition": "ok_broker"}, None

    return "", {}, f"unsupported media_kind: {kind}"
