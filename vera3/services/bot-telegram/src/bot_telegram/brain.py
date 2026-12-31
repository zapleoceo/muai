"""Вопрос «мозгу» и запись реплик разговора — общий путь текста и голоса.

Вынесено из `bot.py`, чтобы голосовое поручение шло РОВНО тем же путём, что
текстовое сообщение боту: тот же запрос в brain-search, та же история
разговора, та же запись ответа событием. Две копии этого пути разъехались бы
при первой же правке. Без импорта aiogram — тестируется без бота.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime

import httpx
from vera_shared.redact_cut import mask_then_cut
from vera_shared.search_client import SEARCH_TIMEOUT_S
from vera_shared.timeutil import utc_naive_now
from vera_shared.voice_help.fact_route import external_facts

log = logging.getLogger(__name__)

SEARCH_URL = os.environ.get("SEARCH_URL", "http://brain-search:8000")
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://gateway:8000")
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")
#: Быстрый вопрос: брокер ждёт до 8+2 с, дольше — исполнителю, а не голосовой цикл.
QUICK_TIMEOUT_S = 15.0


class BrainError(RuntimeError):
    """Поиск ответил не 200 — показать владельцу код, а не пустоту."""


@dataclass(frozen=True)
class BrainAnswer:
    raw: str
    provider: str
    cost_usd: float
    n_results: int
    n_history: int


async def ask_brain(query: str, chat_id: int, user_id: int, *,
                    quick: bool = False, preview: bool = False) -> BrainAnswer:
    if external_facts(query):
        return BrainAnswer(
            raw="Актуальные внешние сведения нельзя подтвердить по личной памяти. "
                "Нужен свежий источник с датой, временем и типом курса. "
                "Передайте проверку существующему уполномоченному исполнителю.",
            provider="external-source-required", cost_usd=0, n_results=0, n_history=0)
    async with httpx.AsyncClient(timeout=QUICK_TIMEOUT_S if quick or preview else SEARCH_TIMEOUT_S) as c:
        r = await c.post(
            f"{SEARCH_URL}/search",
            json={
                "q": query,
                "limit": 15,
                "conversation": {"chat_id": chat_id, "user_id": user_id},
                **({"quick": True} if quick else {}),
                **({"use_agent": False, "budget": "live"} if preview else {}),
            },
            headers={"X-Internal-Secret": INTERNAL_SECRET},
        )
    if r.status_code != 200:
        raise BrainError(f"HTTP {r.status_code}")
    data = r.json()
    return BrainAnswer(
        raw=data.get("answer", "(пустой ответ)"),
        provider=data.get("provider") or "—",
        cost_usd=data.get("cost_usd") or 0.0,
        n_results=len(data.get("results", [])),
        n_history=data.get("history_used", 0),
    )


async def save_event(chat_id: int, msg_id: int, role: str, content: str,
                     sender_id: int | None = None,
                     occurred_at: datetime | None = None, *, reply_to_msg_id: int | None = None,
                     private: bool = False, forwarded: bool = False,
                     verify_reply_id: int | None = None) -> int | None:
    """Записать реплику разговора в events table через gateway.

    role: 'user' (Dima) или 'vera' (bot's answer).
    """
    payload = {
        "source": "vera_chat",
        "source_event_id": f"tg:{chat_id}:{msg_id}:{role}",
        "account": f"chat:{chat_id}",
        "category": role,
        "content_text": content,
        "occurred_at": (occurred_at or utc_naive_now()).isoformat(),
        "metadata": {
            "chat_id": chat_id,
            "sender_id": sender_id,
            "role": role,
            "msg_id": msg_id,
            "private": private,
            "forwarded": forwarded,
            "reply_to_msg_id": reply_to_msg_id,
            **({"verify_reply_id": verify_reply_id} if verify_reply_id else {}),
        },
    }
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(
                f"{GATEWAY_URL}/event/vera_chat",
                json=payload,
                headers={"X-Internal-Secret": INTERNAL_SECRET} if INTERNAL_SECRET else {},
            )
        if r.status_code not in (200, 201):
            log.warning("save_event %s: HTTP %s %s", role, r.status_code, mask_then_cut(r.text, 200))
        elif verify_reply_id:
            data = r.json()
            return 0 if data.get("deduped") else int(data["event_id"])
    except Exception as e:
        log.warning("save_event %s failed: %s", role, type(e).__name__)
    return None
