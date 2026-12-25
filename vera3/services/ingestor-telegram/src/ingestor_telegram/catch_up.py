"""Telegram: дочитка пропущенного после подключения и буфер несохранённого на диске.

Сессия живёт в `StringSession` из БД, а такая сессия не хранит состояние
обновлений (pts). Поэтому после рестарта контейнера или переподключения
слушателя Telegram не досылает то, что пришло, пока нас не было: такие
сообщения раньше терялись. После каждого подключения `recover_forever`
проходит диалоги, где были сообщения после последнего принятого события,
и сохраняет их через тот же `save_message`. Дубли отсекает атомарный дедуп
`insert_events`.

Сообщение, которое живой путь не смог записать (например, база недоступна),
попадает в буфер на диске: `<TELEGRAM_SESSION_DIR>/pending/<слот>.jsonl`,
том `vera3_tg_sessions`. В буфере только номера чата и сообщения, текста нет.
Буфер разбирается после дочитки и затем раз в `TG_PENDING_RETRY_S` секунд:
сообщение заново читается из Telegram и сохраняется. Удалённое в Telegram
сообщение уходит из буфера с записью в журнал.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("tg")

# Глубже окна не дочитываем: после долгого простоя это уже бэкфилл.
CATCHUP_MAX_H = max(1, int(os.environ.get("TG_CATCHUP_MAX_H", "72")))
# Запас назад от последнего принятого события: часы клиента и сервера расходятся.
CATCHUP_OVERLAP_MIN = max(0, int(os.environ.get("TG_CATCHUP_OVERLAP_MIN", "10")))
CATCHUP_DIALOGS = max(1, int(os.environ.get("TG_CATCHUP_DIALOGS", "500")))
CATCHUP_PER_CHAT = max(1, int(os.environ.get("TG_CATCHUP_PER_CHAT", "300")))
PENDING_RETRY_S = max(5, int(os.environ.get("TG_PENDING_RETRY_S", "60")))

Saver = Callable[[Any], Awaitable[None]]


def pending_dir() -> Path:
    """Каталог буфера. По умолчанию на томе сессий, он переживает рестарт."""
    explicit = os.environ.get("TG_PENDING_DIR", "")
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("TELEGRAM_SESSION_DIR", "/sessions")) / "pending"


def _buffer_file(slot_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(slot_id)) or "primary"
    return pending_dir() / f"{safe}.jsonl"


def remember_unsaved(slot_id: str, chat_id: Any, msg_id: Any) -> bool:
    """Записать номер несохранённого сообщения на диск. False — записать не вышло."""
    try:
        chat, number = int(chat_id), int(msg_id)
    except (TypeError, ValueError):
        log.error("Telegram: сообщение без номера чата не попало в буфер")
        return False
    path = _buffer_file(slot_id)
    line = json.dumps({"chat_id": chat, "msg_id": number,
                       "at": utc_naive_now().isoformat(timespec="seconds")})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        log.error("Telegram: буфер на диске недоступен (%s), сообщение %s:%s не сохранено",
                  type(exc).__name__, chat, number)
        return False
    log.warning("Telegram: сообщение %s:%s отложено в буфер на диске", chat, number)
    return True


def load_unsaved(slot_id: str) -> list[dict[str, Any]]:
    """Записи буфера слота. Повреждённые строки пропускаются с записью в журнал."""
    path = _buffer_file(slot_id)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except OSError as exc:
        log.warning("Telegram: буфер не читается (%s)", type(exc).__name__)
        return []
    entries = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
            entries.append({**item, "chat_id": int(item["chat_id"]),
                            "msg_id": int(item["msg_id"])})
        except (ValueError, KeyError, TypeError):
            log.warning("Telegram: повреждённая строка буфера пропущена")
    return entries


def _rewrite(slot_id: str, entries: list[dict[str, Any]]) -> None:
    path = _buffer_file(slot_id)
    if not entries:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for item in entries:
            fh.write(json.dumps(item) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


async def drain_unsaved(client: Any, slot_id: str, save: Saver) -> int:
    """Сохранить сообщения из буфера. → сколько записей ушло из буфера."""
    entries = load_unsaved(slot_id)
    done: set[tuple[int, int]] = set()
    for item in entries:
        key = (item["chat_id"], item["msg_id"])
        if key in done:
            continue
        try:
            msg = await client.get_messages(item["chat_id"], ids=item["msg_id"])
            if msg is None:
                log.warning("Telegram: сообщение %s:%s из буфера удалено в Telegram", *key)
            else:
                await save(msg)
            done.add(key)
        except Exception as exc:  # noqa: BLE001 — запись остаётся до следующей попытки
            log.warning("Telegram: буфер, %s:%s пока не сохранено (%s)", *key, type(exc).__name__)
    if not done:
        return 0
    # Перечитываем перед перезаписью: живой путь мог дописать строки во время разбора.
    try:
        _rewrite(slot_id, [e for e in load_unsaved(slot_id)
                           if (e["chat_id"], e["msg_id"]) not in done])
    except OSError as exc:
        log.warning("Telegram: буфер не перезаписан (%s), повтор будет без потерь",
                    type(exc).__name__)
    log.info("Telegram: из буфера разобрано %d сообщений", len(done))
    return len(done)


async def last_received(account: str) -> datetime | None:
    """Время приёма последнего события аккаунта в пределах окна дочитки."""
    floor = utc_naive_now() - timedelta(hours=CATCHUP_MAX_H)
    async with get_session() as s:
        return await s.scalar(
            select(func.max(EventRow.received_at))
            .where(EventRow.received_at >= floor)
            .where(EventRow.source == "telegram")
            .where(EventRow.account == account))


async def catch_up_since(account: str) -> datetime:
    """Откуда дочитывать: последнее принятое минус запас, не глубже окна."""
    floor = utc_naive_now() - timedelta(hours=CATCHUP_MAX_H)
    last = await last_received(account)
    if last is None:
        log.info("Telegram: событий аккаунта за %d ч нет, дочитка от края окна", CATCHUP_MAX_H)
        return floor
    return max(floor, last - timedelta(minutes=CATCHUP_OVERLAP_MIN))


def _naive(value: Any) -> datetime | None:
    """Время Telethon (UTC с поясом) → наивное UTC, как в базе."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


async def catch_up_missed(client: Any, since: datetime, save: Saver, slot_id: str) -> int:
    """Прочитать сообщения не старше `since` в недавно активных диалогах. → прочитано.

    Сообщение, которое не удалось записать, уходит в буфер на диске."""
    read = 0
    async for dialog in client.iter_dialogs(limit=CATCHUP_DIALOGS):
        date = _naive(getattr(dialog, "date", None))
        if date is None or date < since:
            if getattr(dialog, "pinned", False):
                continue  # закреплённые стоят первыми вне порядка по времени
            break
        count = 0
        async for msg in client.iter_messages(dialog.entity, limit=CATCHUP_PER_CHAT):
            when = _naive(getattr(msg, "date", None))
            if when is None:
                continue
            if when < since:
                break
            count += 1
            try:
                await save(msg)
            except Exception as exc:  # noqa: BLE001 — одно сообщение не рвёт дочитку
                log.warning("Telegram: дочитка, сообщение не записано (%s)", type(exc).__name__)
                remember_unsaved(slot_id, getattr(dialog, "id", None), getattr(msg, "id", None))
        if count >= CATCHUP_PER_CHAT:
            log.warning("Telegram: дочитка диалога %s упёрлась в %d сообщений, "
                        "более ранние не дочитаны", getattr(dialog, "id", "?"), CATCHUP_PER_CHAT)
        read += count
        await asyncio.sleep(0.2)
    return read


class CachedMe:
    """Клиент Telethon с запомненным `get_me`: дочитка не просит профиль на каждое сообщение."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self._me: Any = None

    async def get_me(self, *args: Any, **kwargs: Any) -> Any:
        if args or kwargs:
            return await self._client.get_me(*args, **kwargs)
        if self._me is None:
            self._me = await self._client.get_me()
        return self._me

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._client(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


async def recover_forever(client: Any, slot_id: str, account: str, save: Saver) -> None:
    """После подключения: дочитка, разбор буфера, дальше разбор буфера по таймеру."""
    try:
        since = await catch_up_since(account)
        read = await catch_up_missed(client, since, save, slot_id)
        log.info("Telegram: дочитка с %s завершена, прочитано %d сообщений",
                 since.isoformat(timespec="minutes"), read)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — дочитка повторится при следующем подключении
        log.warning("Telegram: дочитка прервана (%s)", type(exc).__name__)
    while True:
        try:
            await drain_unsaved(client, slot_id, save)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("Telegram: разбор буфера прерван (%s)", type(exc).__name__)
        await asyncio.sleep(PENDING_RETRY_S)
