"""Очереди маршрутов Брокера для агентов Веры: имена и откат на capability.

`AGENT_QUEUES=on` включает все очереди, список имён через запятую — только названные;
без неё все вызовы идут по capability.
Агент зовёт Брокер по `queue=`; если Брокер прямо отвечает «очереди нет»
или «очереди выключены» (структурный `error`: 404 queue_absent или 503 queues_off, stage=before_job), вызов идёт по capability, как раньше. Текст отказа смотрим
только у старого Брокера без `error.type`. Любой другой отказ откатом не считается. Отсутствие очереди запоминается на минуту.
"""
from __future__ import annotations

import time

from vera_shared import flags

TRIAGE_QUEUE = "agent.triage"
MEDIA_VISION_QUEUE = "agent.media-vision"
SESSION_PARSER_QUEUE = "agent.session-parser"
KNOWLEDGE_FACTS_QUEUE = "agent.knowledge-facts"
# Системные очереди Брокера повторяют цепочки этих capability (встроены в Брокер).
SYSTEM_QUEUES = {"chat:fast": "chat-fast", "chat:smart": "chat-smart"}

# Структурный отказ Брокера до создания задачи: только эти пары статуса и `error.type`,
# и только со `stage=before_job`.
STRUCTURED_ABSENT = {404: "queue_absent", 503: "queues_off"}
STAGE_BEFORE_JOB = "before_job"
# Старый Брокер без поля `error`: подтверждённая форма — эта пара статуса и текста.
LEGACY_ABSENT = {404: "unknown route queue", 503: "route queues are switched off"}
_ABSENT_TTL_S = 60.0
_absent_until: dict[str, float] = {}


def queue_enabled(queue: str) -> bool:
    """Включена ли очередь: `on` — любая, иначе только названная в списке `AGENT_QUEUES`."""
    names = {name.strip().lower() for name in flags.text("AGENT_QUEUES").split(",")}
    return names == {"on"} or queue.lower() in names


def system_queue_for(capability: str) -> str | None:
    return SYSTEM_QUEUES.get(capability)


def is_queue_absent(status: int | None, message: str, refusal: dict | None = None) -> bool:
    """Откат на capability разрешён только при подтверждённом отказе до создания задачи.

    Есть структура `error` — решает только она: пара 404/queue_absent или 503/queues_off и
    stage=before_job; иная пара или стадия — не откат и без текстового запасного пути.
    Структуры нет (старый Брокер) — пара статуса и своего текста."""
    if refusal is not None:
        return (status in STRUCTURED_ABSENT and refusal.get("type") == STRUCTURED_ABSENT[status]
                and refusal.get("stage") == STAGE_BEFORE_JOB)
    return status in LEGACY_ABSENT and LEGACY_ABSENT[status] in message


def queue_usable(queue: str) -> bool:
    return queue_enabled(queue) and _absent_until.get(queue, 0.0) <= time.monotonic()


def mark_absent(queue: str) -> None:
    _absent_until[queue] = time.monotonic() + _ABSENT_TTL_S


def reset_absent() -> None:
    _absent_until.clear()
