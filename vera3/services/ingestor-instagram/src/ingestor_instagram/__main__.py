"""Instagram DM polling ingestor.

Каждые POLL_INTERVAL_S секунд:
  1. Загружает session JSON из БД, восстанавливает instagrapi Client
  2. Тащит direct_threads, для каждого треда — direct_messages
  3. Дедуп через source_event_id="ig:{thread_id}:{message_id}"
  4. Сохраняет новые как event source='instagram'
"""
from __future__ import annotations

import asyncio
import json
import logging
import os

import httpx
from instagrapi import Client
from instagrapi.exceptions import ChallengeRequired, LoginRequired
from sqlalchemy import select, update
from vera_shared.crypto import decrypt
from vera_shared.db.engine import get_session, init_engine
from vera_shared.db.models import EventRow
from vera_shared.db.models_sources import InstagramSessionRow
from vera_shared.graph.repo import upsert_entity
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("ig")


class SessionDead(Exception):
    """Сессия IG протухла/челлендж — нужен ручной ре-логин."""


GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://gateway:8000")
INTERNAL_SECRET = os.environ.get("INTERNAL_SECRET", "")
POLL_INTERVAL_S = int(os.environ.get("IG_POLL_INTERVAL_S", "90"))
THREADS_PER_POLL = int(os.environ.get("IG_THREADS_PER_POLL", "20"))
# Потолок сообщений на тред за прогон — safety от потери при активной переписке
# (>окна между поллами). Ранний выход по уже виденным делает это дёшево.
MSGS_PER_THREAD = int(os.environ.get("IG_MSGS_PER_THREAD", "50"))


async def load_client() -> tuple[Client, str]:
    async with get_session() as s:
        row = (await s.execute(
            select(InstagramSessionRow)
            .where(InstagramSessionRow.is_active.is_(True))
            .order_by(InstagramSessionRow.id.desc())
        )).scalar_one_or_none()
    if row is None:
        raise RuntimeError("No active Instagram session in DB")
    settings = json.loads(decrypt(row.session_json_enc))
    cl = Client()
    cl.delay_range = [2, 5]
    cl.set_settings(settings)
    return cl, row.username


async def post_event(payload: dict) -> None:
    async with httpx.AsyncClient(timeout=15) as c:
        response = await c.post(f"{GATEWAY_URL}/event/instagram", json=payload,
                                headers={"X-Internal-Secret": INTERNAL_SECRET})
        response.raise_for_status()


async def _existing_sids(sids: list[str]) -> set[str]:
    """Один запрос вместо N — какие source_event_id уже в БД."""
    if not sids:
        return set()
    async with get_session() as s:
        rows = (await s.execute(
            select(EventRow.source_event_id).where(
                EventRow.source == "instagram",
                EventRow.source_event_id.in_(sids),
            )
        )).scalars().all()
    return set(rows)


def _author(sender_id, owner_id, username: str, users) -> tuple[str, str, str | None]:
    """Missing membership is never evidence that the account holder wrote a message."""
    if not sender_id or not owner_id:
        return "unknown", "unknown", None
    if str(sender_id) == str(owner_id):
        return "sent", "self", username
    peer = next((u for u in users if str(u.pk) == str(sender_id)), None)
    name = (getattr(peer, "username", None) or "").strip()
    return "received", "counterparty", name or None


async def poll_once(cl: Client, username: str) -> int:
    """Один цикл polling. Возвращает кол-во новых сообщений."""
    try:
        threads = await asyncio.to_thread(cl.direct_threads, amount=THREADS_PER_POLL)
    except (LoginRequired, ChallengeRequired) as e:
        raise SessionDead(str(e)) from e
    saved = 0
    for t in threads:
        try:
            msgs = await asyncio.to_thread(cl.direct_messages, t.id, amount=MSGS_PER_THREAD)
        except (LoginRequired, ChallengeRequired) as e:
            raise SessionDead(str(e)) from e
        except Exception as e:
            log.warning("thread %s msgs fetch failed: %s", t.id, e)
            continue

        chat_title = ", ".join(u.username for u in t.users if u.username) or t.thread_title or "(no users)"
        is_group = len(t.users) > 1

        seen = await _existing_sids([f"ig:{t.id}:{m.id}" for m in msgs])
        for m in msgs:
            sid = f"ig:{t.id}:{m.id}"
            if sid in seen:
                continue

            sender_id = getattr(m, "user_id", None)
            direction, author_role, sender_username = _author(sender_id, cl.user_id, username, t.users)

            text = (m.text or "").strip()
            if not text:
                if getattr(m, "media_share", None):
                    text = "[shared post]"
                elif getattr(m, "media", None):
                    text = "[media]"
                elif getattr(m, "voice_media", None):
                    text = "[voice]"
                elif getattr(m, "clip", None):
                    text = "[reel]"
                else:
                    text = "[non-text message]"

            sender_label = f"@{sender_username}" if sender_username else "Неизвестный автор"
            author_label = "Я" if author_role == "self" else sender_label

            content = (
                f"Author: {author_label} [{author_role}]\n"
                f"From: {sender_label}\n"
                f"Chat: {chat_title}\n"
                f"Date: {m.timestamp.isoformat() if m.timestamp else ''}\n"
                f"Direction: {direction}\n"
                f"---\n{text[:6000]}"
            )

            payload = {
                "source": "instagram",
                "source_event_id": sid,
                "account": username,
                "category": "group" if is_group else "user",
                "content_text": content,
                "occurred_at": (m.timestamp or utc_naive_now()).isoformat(),
                "metadata": {
                    "thread_id": str(t.id),
                    "thread_title": chat_title,
                    "is_group": is_group,
                    "sender_id": sender_id,
                    "sender_username": sender_username,
                    "direction": direction,
                    "author_role": author_role,
                    "author_label": author_label,
                    "message_id": m.id,
                    "item_type": getattr(m, "item_type", None),
                },
            }
            try:
                await post_event(payload)
                saved += 1
            except Exception as e:
                log.warning("post_event failed for %s: %s", sid, e)
                continue

            # Identity graph: собеседник DM → person entity с alias
            # (instagram, user:<pk>). Свои исходящие не сущность.
            if direction == "received" and sender_username:
                try:
                    await upsert_entity(
                        type="person", name=sender_username,
                        source="instagram", identifier=f"user:{sender_id}",
                        display_name=sender_username,
                        attributes={"username": sender_username,
                                    "ig_user_id": sender_id},
                    )
                except Exception as e:
                    log.warning("entity sync failed for @%s: %s", sender_username, e)
    return saved


async def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    await init_engine()

    # Нет активной сессии (не подключено / протухла) — не роняем процесс:
    # restart:unless-stopped устроил бы вечный crash-loop, шумящий в мониторинге.
    # Ждём и периодически перепроверяем — подхватит сессию сама после ре-логина.
    while True:
        try:
            cl, username = await load_client()
            break
        except RuntimeError as e:
            log.warning("Нет активной Instagram-сессии (%s) — жду ре-логин, "
                        "проверка через 10 мин", e)
            await asyncio.sleep(600)

    log.info("Loaded Instagram session for @%s, poll every %ss", username, POLL_INTERVAL_S)

    while True:
        try:
            n = await poll_once(cl, username)
            if n:
                log.info("polled: %d new messages saved", n)
            async with get_session() as s:
                await s.execute(
                    update(InstagramSessionRow)
                    .where(InstagramSessionRow.username == username)
                    .values(last_polled_at=utc_naive_now())
                )
        except SessionDead as e:
            # Сессия мертва — помечаем неактивной (оператор увидит в UI) и
            # выходим, вместо вечного долбления в мёртвую сессию.
            log.error("Instagram-сессия @%s протухла — нужен ре-логин: %s", username, e)
            async with get_session() as s:
                await s.execute(
                    update(InstagramSessionRow)
                    .where(InstagramSessionRow.username == username)
                    .values(is_active=False)
                )
            return
        except Exception as e:
            log.exception("poll failed: %s", e)

        await asyncio.sleep(POLL_INTERVAL_S)


if __name__ == "__main__":
    asyncio.run(main())
