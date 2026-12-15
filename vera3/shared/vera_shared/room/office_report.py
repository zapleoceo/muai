"""Owner-facing summary of an ordinary Office closure, without external lookups."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import quote

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.redact import redact_secrets

_OWNER_ZONE = timezone(timedelta(hours=7))
# Restrict technical filtering to recognisable artefacts. Ordinary numbers, names,
# dates and negative outcomes ("не удалось") must survive unchanged.
_ARTIFACT = re.compile(
    r"(?i)https?://\S+|(?:[a-z]:[\\/]|/(?:home|root|srv|opt|tmp|var)/)\S+"
    r"|\b(?=[a-f0-9]*\d)(?=[a-f0-9]*[a-f])(?:[a-f0-9]{7,40})\b"
    r"|\b(?:PR|MR|SHA|run|commit|коммит)\s*[:=#]?\s*(?:\d+|[a-f0-9]{7,40})\b"
    r"|\b(?:task_id|event_id|fencing_token|lease_holder|request_id|status)\s*[:=]\s*\S+")
_NOISE = re.compile(
    r"(?i)^(?:sha|commit|ветка|branch|pytest|ruff|git|ci|cd|docker|traceback|debug|info|"
    r"artifact|артефакт|протокол|тесты|checks?|проверки|ссылки|лог|логи|status)\b"
    r"|^\d+ (?:pass|failed|skipped)\b|^(?:готово|закрыто|выполнено|done|ok)[.!]?$")
_LEAD = re.compile(r"(?i)^(?:результат|итог|выполнено|готово|сделано|result)\s*[:—-]\s*")
_COST_LABEL = re.compile(r"(?i)^(?:фактические (?:затраты|расходы)(?: по задаче)?|"
                         r"списано за задачу|actual task cost)\s*[:—-]\s*")
_NUMBER = r"\d{1,10}(?:[.,]\d{1,9})?"
_AMOUNT = re.compile(rf"(?:[$€₴₽₫] *{_NUMBER}|{_NUMBER} *(?:USD|EUR|UAH|RUB|VND|[$€₴₽₫]))",
                     re.IGNORECASE | re.ASCII)
_CODE = re.compile(r"~~~[\s\S]*?(?:~~~|$)|\x60{3}[\s\S]*?(?:\x60{3}|$)")


def _expense(note: str | None) -> str:
    """Only the closing executor can declare the task total, on a separate line."""
    lines = [line.strip() for line in _CODE.sub("", note or "").splitlines()]
    declarations = [_COST_LABEL.sub("", line).strip() for line in lines if _COST_LABEL.match(line)]
    if len(declarations) == 1 and _AMOUNT.fullmatch(declarations[0]):
        return f"Затраты по отчёту исполнителя — {declarations[0]}"
    return "Нет данных об учтённых затратах по задаче."


def _summary(value: str | None, limit: int, *, title: bool = False) -> str:
    cleaned = redact_secrets(value or "")
    cleaned = _CODE.sub("", cleaned)
    for part in re.split(r"\n|;\s+|(?<=[.!?])\s+", cleaned):
        part = _LEAD.sub("", part.strip(" \t-*•✅"))
        part = " ".join(_ARTIFACT.sub("", part).split()).strip(" ·:—,|#-*")
        if not any(c.isalpha() for c in part) or (not title and (_NOISE.search(part) or _COST_LABEL.match(part))):
            continue
        if len(part) > limit:
            part = part[:limit].rsplit(" ", 1)[0].rstrip(" .,") + "…"
        return part
    return ""


def _local(at: datetime) -> datetime:
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(_OWNER_ZONE)


def closure_report(task: RoomTaskRow, event: RoomTaskEventRow, first: datetime | None) -> str:
    """The closing session can differ from both the creator and the assigned PM."""
    title = _summary(task.title, 150, title=True) or "Задача Офиса"
    result = (_summary(event.text, 320) or _summary(task.last_progress_text, 320)
              or "Исполнитель закрыл задачу без описания результата.")
    who = " ".join(redact_secrets(event.session or event.agent or "").split())[:128]
    actor = f"Исполнитель — {who}" if who else "Исполнитель не указан"
    timing = "Время начала не записано"
    end = _local(event.at)
    if first and (start := _local(first)) <= end:
        minutes, seconds = divmod(int((end - start).total_seconds()), 60)
        hours, minutes = divmod(minutes, 60)
        timing = (f"Начало работы — {start:%d.%m.%Y в %H:%M} (UTC+7)\n"
                  f"До закрытия прошло {hours:02}:{minutes:02}:{seconds:02}")
    # usage_log.event_id identifies a memory event, not a Room task event. Do not
    # treat an accidental numeric match or calendar time as a billable expense.
    link = "https://dima.veranda.my/office/hourly/detail/main/" + quote(task.task_id, safe="")
    return (f"✅ {title}\n\n{result}\n\n{actor}\n{timing}\n"
            f"{_expense(event.text)}\n\nПодробности в карточке\n{link}")

