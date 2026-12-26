"""Формат файла сессии в очереди: JSON Lines, чтение в тело запроса.

Строки: `{"kind": "header", …}`, реплики `{"kind": "u", "at", "stream",
"text"}` и `{"kind": "footer", "ended_at"}`. Пишет файл `outbox.Outbox`,
отправляет `sender.Sender`. Формат не меняется между версиями: файлы, которые
накопил прежний слушатель, читаются этим кодом.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from vera_listener.disk_queue import BrokenQueueFile

log = logging.getLogger("listener.outbox")


def _records(path: Path) -> tuple[list[dict[str, Any]], bool]:
    """Строки-объекты файла очереди. → (записи, было ли в файле хоть что-то).

    Оборванная строка (падение посреди записи) и строка не-объект (`[]`, `5`)
    пропускаются: остальное цело. Не UTF-8 — `BrokenQueueFile`; ошибка чтения
    (`OSError`) уходит вызывающему как есть.
    """
    try:
        text = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        raise BrokenQueueFile("не UTF-8") from e
    records: list[dict[str, Any]] = []
    content = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        content = True
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    return records, content


def read_header(path: Path) -> dict[str, Any] | None:
    """Заголовок сессии; нечитаемый или повреждённый файл → None."""
    try:
        records, _content = _records(path)
    except (OSError, BrokenQueueFile):
        return None
    return next((rec for rec in records if rec.get("kind") == "header"), None)


def load_payload(path: Path) -> dict[str, Any] | None:
    """Файл очереди → тело запроса для /v1/voice/session.

    None — слать нечего (пустой файл, сессия без реплик). Повреждённый файл
    (не UTF-8, ни одного заголовка при непустом содержимом, заголовок без
    `started_at`, негодные `part` или `at`) — `BrokenQueueFile`: такой файл
    откладывают в failed/, а не удаляют. `OSError` уходит вызывающему.
    """
    header: dict[str, Any] | None = None
    footer: dict[str, Any] | None = None
    utterances: list[dict[str, Any]] = []
    records, content = _records(path)
    for rec in records:
        kind = rec.get("kind")
        if kind == "header":
            header = rec
        elif kind == "footer":
            footer = rec
        elif kind == "u":
            at = rec.get("at", 0.0)
            if not isinstance(at, (int, float)) or isinstance(at, bool):
                raise BrokenQueueFile("негодное время реплики")
            utterance = {"at": at,
                         "stream": str(rec.get("stream") or "mic"),
                         "text": str(rec.get("text") or "")}
            # Имя говорящего и метка эха ставятся уже после чтения, при
            # закрытии сессии. Но файл могли записать и раньше — при
            # разборе очереди после падения; тогда они уже в строке.
            for extra in ("speaker", "echo"):
                if rec.get(extra):
                    utterance[extra] = rec[extra]
            utterances.append(utterance)

    if header is None:
        if content:
            raise BrokenQueueFile("нет заголовка")
        return None
    started_at = header.get("started_at")
    if not isinstance(started_at, str) or not started_at:
        raise BrokenQueueFile("в заголовке нет started_at")
    try:
        part = int(header.get("part") or 1)
    except (TypeError, ValueError) as e:
        raise BrokenQueueFile("негодный part") from e
    if part < 1:
        raise BrokenQueueFile("негодный part")
    if not utterances:
        return None
    ended_at = (footer or {}).get("ended_at")
    if not isinstance(ended_at, str) or not ended_at:
        ended_at = _end_from_utterances(started_at, utterances)
    return {
        "started_at": started_at,
        "ended_at": ended_at,
        "app": header.get("app"),
        "window_title": header.get("window_title"),
        "device_hint": header.get("device_hint"),
        # Файлы, записанные до появления meeting_id, ещё лежат в очереди —
        # для них часть одна, а встреча совпадает с сессией.
        "meeting_id": header.get("meeting_id") or path.stem,
        "part": part,
        "utterances": utterances,
    }


def read_payload(path: Path) -> dict[str, Any] | None:
    """Как `load_payload`, но без исключений: повреждённый или нечитаемый
    файл → None. Для тех, кому важно только «есть что слать»."""
    try:
        return load_payload(path)
    except BrokenQueueFile as e:
        log.error("файл очереди %s повреждён: %s", path.name, e)
    except OSError as e:
        log.error("не прочитал %s: %s", path, e)
    return None


def _end_from_utterances(started_at: str, utterances: list[dict[str, Any]]) -> str:
    """Футера нет (падение посреди звонка) — конец берём по последней реплике."""
    last = max((float(u.get("at", 0.0)) for u in utterances), default=0.0)
    try:
        return (datetime.fromisoformat(started_at) + timedelta(seconds=last)).isoformat()
    except ValueError:
        return started_at
