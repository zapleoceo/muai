"""Owner-facing summary of an ordinary Office closure, without external lookups."""
from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.redact import MASK, redact_secrets
from vera_shared.redact_view import redact_view

_OWNER_ZONE = timezone(timedelta(hours=7))
# Restrict technical filtering to recognisable artefacts. Ordinary numbers, names,
# dates and negative outcomes ("не удалось") must survive unchanged.
_ARTIFACT = re.compile(
    r"(?i)https?://\S+|(?:[a-z]:[\\/]|/(?:home|root|srv|opt|tmp|var)/)\S+"
    r"|\b(?=[a-f0-9]*\d)(?=[a-f0-9]*[a-f])(?:[a-f0-9]{7,40})\b"
    r"|\b(?:PR|MR|SHA|run|commit|коммит)\s*[:=#]?\s*(?:\d+|[a-f0-9]{7,40})\b"
    r"|\b(?:task_id|event_id|fencing_token|lease_holder|request_id|status)\s*[:=]\s*\S+")
_NOISE = re.compile(
    r"(?i)^(?:PR|MR|SHA|run|commit|коммит|ветка|branch|pytest|ruff|git|ci|cd|docker|traceback|debug|info|"
    r"artifact|артефакт|протокол|тесты|checks?|проверки|ссылки|лог|логи|status)\b"
    r"|^(?:ссылка|link)\s*:?\s*https?://\S+$"
    r"|^\d+ (?:pass(?:ed)?|failed|skipped)\b|^(?:готово|закрыто|выполнено|done|ok)[.!]?$")
_MASKED_FIELD = re.compile(
    r"(?i)\b(?:[\w.-]+_)?(?:api[_-]?key|token|secret|password|токен|пароль)\s*[:=]\s*"
    r"(?!(?:не|нет|без|no|not)(?:\s|$))\S+"
    rf"|(?:\b[\w.-]+\s*[:=]\s*)?(?:bearer\s+|password\s+|пароль\s+)?{re.escape(MASK)}")
_LIMITATION = re.compile(
    r"(?i)\b(?:не|нет|без|нельзя|только|недоступ\w*|ограничени\w*|not|no|only|cannot|without)\b")
_LEAD = re.compile(r"(?i)^(?:результат|итог|выполнено|готово|сделано|result)\s*[:—-]\s*")
_COST_LABEL = re.compile(r"(?i)^(?:фактические (?:затраты|расходы)(?: по задаче)?|"
                         r"списано за задачу|actual task cost)\s*[:—-]\s*")
_NUMBER = r"\d{1,10}(?:[.,]\d{1,9})?"
_AMOUNT = re.compile(rf"(?:[$€₴₽₫] *{_NUMBER}|{_NUMBER} *(?:USD|EUR|UAH|RUB|VND|[$€₴₽₫]))",
                     re.IGNORECASE | re.ASCII)
_CODE = re.compile(r"~~~[\s\S]*?(?:~~~|$)|\x60{3}[\s\S]*?(?:\x60{3}|$)")
_INBOX_TASK = re.compile(r"vera-inbox-([1-9][0-9]*)")


def _expense(note: str | None) -> str:
    """Only the closing executor can declare the task total, on a separate line."""
    lines = [line.strip() for line in _CODE.sub("", note or "").splitlines()]
    declarations = [_COST_LABEL.sub("", line).strip() for line in lines if _COST_LABEL.match(line)]
    if len(declarations) == 1 and _AMOUNT.fullmatch(declarations[0]):
        return f"Затраты по отчёту исполнителя — {declarations[0]}"
    return "Нет данных об учтённых затратах по задаче."


def _clip(part: str, limit: int) -> str:
    """Keep a late qualification in view even in a single long sentence."""
    if len(part) <= limit:
        return part
    warning = _LIMITATION.search(part)
    if warning and warning.start() >= limit // 2:
        # Include the subject before the negation where possible.
        start = part.find(" ", warning.start() - limit // 3, warning.start())
        offset = start + 1 if start >= 0 else warning.start()
        part = "…" + part[offset:]
        if len(part) <= limit:
            return part
    return part[:limit - 1].rsplit(" ", 1)[0].rstrip(" .,") + "…"


def _fit_result(parts: list[str], priority: set[int], limit: int) -> str:
    """Keep explicit outcomes and limitations first, then restore the original order."""
    full = " ".join(parts)
    if len(full) <= limit:
        return full
    chosen: dict[int, str] = {}
    remaining = limit
    order = sorted(range(len(parts)),
                   key=lambda i: (not _LIMITATION.search(parts[i]), i not in priority))
    for i in order:
        if len(parts[i]) <= remaining:
            chosen[i] = parts[i]
        elif not chosen or (i in priority and remaining >= limit // 2):
            chosen[i] = _clip(parts[i], remaining)
        else:
            continue
        remaining -= len(chosen[i]) + 1
    return " ".join(chosen[i] for i in sorted(chosen))


def _summary(value: str | None, limit: int, *, title: bool = False) -> str:
    # Mask spoken passwords first, while sentence boundaries are still intact.
    cleaned = redact_view(redact_secrets(_CODE.sub("\n", value or "")))
    parts: list[str] = []
    priority: set[int] = set()
    for part in re.split(r"\n|(?<=[.!?;])\s+", cleaned):
        part, labelled = _LEAD.subn("", part.strip(" \t-*•✅"))
        if not title and (_NOISE.search(part) or _COST_LABEL.match(part)):
            continue
        part = _MASKED_FIELD.sub("", _ARTIFACT.sub("", part))
        part = " ".join(part.split()).strip(" ·:—,|#-*")
        if not any(c.isalpha() for c in part):
            continue
        if title:
            return _clip(part, limit)
        if labelled:
            priority.add(len(parts))
        parts.append(part)
    return _fit_result(parts, priority, limit)


def _local(at: datetime) -> datetime:
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(_OWNER_ZONE)


def _card_label(task_id: str) -> str:
    match = _INBOX_TASK.fullmatch(task_id)
    return f"№{match[1]}" if match else "Карточка"


def task_link(task_id: str, room: str = "main") -> str:
    return f"https://my.zapleo.com/#task:{quote(room, safe='')}:{quote(task_id, safe='')}"


def _card_heading(title: str, task_id: str) -> str:
    label = _card_label(task_id)
    if label.startswith("№") and title.endswith(" " + label):
        title = title.removesuffix(" " + label).rstrip(" ·")
    return f"{title} · {label} {task_link(task_id)}"


def render_closure_notice(body: str, task_id: str) -> tuple[str, str]:
    """Make only the verified card label a link. Keep the URL inline for plain fallback."""
    link = task_link(task_id)
    legacy_footer = f"\n\nПодробности в карточке\n{link}"
    if body.startswith("✅ ") and body.endswith(legacy_footer):
        header, sep, rest = body.removesuffix(legacy_footer).partition("\n")
        body = _card_heading(header, task_id) + sep + rest

    header, sep, rest = body.partition("\n")
    label = _card_label(task_id)
    stem = header.removesuffix(f" · {label} {link}")
    if stem == header:
        return escape(body, quote=False), body
    html = f'{escape(stem, quote=False)} · <a href="{escape(link)}">{escape(label)}</a>'
    return html + escape(sep + rest, quote=False), body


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
    heading = _card_heading(f"✅ {title}", task.task_id)
    return f"{heading}\n\n{result}\n\n{actor}\n{timing}\n{_expense(event.text)}"
