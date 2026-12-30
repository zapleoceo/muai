"""Apply owner guidance inside the existing triage request for confirmed work sources."""
from __future__ import annotations

import re
from collections.abc import Sequence

from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.inbox.project_prompts import default_project_prompt
from vera_shared.inbox.project_rules import PROJECT_RULES_KIND, PROJECT_RULES_MAX_CHARS
from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.accounts import WORK_CONTOUR
from vera_shared.knowledge.event_context import load_contexts
from vera_shared.knowledge.mode import FactsMode, facts_mode, facts_since
from vera_shared.knowledge.sift import COMPLEX_CHARS
from vera_shared.knowledge.work_scope import WORK_SOURCES, known_work_rows
from vera_shared.llm.client import LLMJobPending
from vera_shared.redact_cut import mask_then_cut
from vera_shared.text_chunks import llm_excerpt

_PENDING = re.compile(r"broker async call failed: job ([1-9][0-9]*) still pending after [0-9]+s(?:; itstep=([0-9,]+))?")
_IDS_CHARS = 100  # The retry note is stored in an existing 200-character field.


class ScopedJobStopped(RuntimeError):
    """The existing job cannot supply a scoped result and must not be replaced."""


def _short_message(row: EventRow) -> bool:
    text = mask_then_cut(message_body(row.content_text or ""), llm_excerpt).strip()
    return 0 < len(text) < COMPLEX_CHARS


def pending_job(rows: Sequence[EventRow]) -> tuple[int | None, set[int]]:
    errors = {getattr(row, "triage_error", None) for row in rows}
    if (len(errors) == 1 and (found := _PENDING.fullmatch(next(iter(errors)) or ""))
            and (found[2] or any(row.source in WORK_SOURCES for row in rows))):
        return int(found[1]), {int(key) for key in (found[2] or "").split(",") if key}
    return None, set()


def retain_scope(error: LLMJobPending, event_ids: set[int]) -> LLMJobPending:
    stamp = _PENDING.fullmatch(str(error))
    if stamp is None or not event_ids:
        return error
    note = ",".join(str(key) for key in sorted(event_ids))
    return LLMJobPending(error.job_id, f"{stamp[0].split(';', 1)[0]}; itstep={note}")


async def guidance(rows: Sequence[EventRow]) -> tuple[str, set[int]]:
    since = facts_since()
    if since is None or facts_mode() is not FactsMode.RULES:
        return "", set()
    candidates = [row for row in rows if row.source in WORK_SOURCES
                  and getattr(row, "received_at", None) is not None and row.received_at >= since and _short_message(row)]
    if not candidates:
        return "", set()
    async with get_session() as s:
        bound = await known_work_rows(s, rows)
        if bound != {row.id for row in rows}:
            return "", set()  # Keep the existing call intact without mixing project instructions.
        contexts = await load_contexts(s, bound, unmarked_is_work=True)
        if set(contexts) != bound or any(
            context.private or context.project not in (None, "other", WORK_CONTOUR)
            for context in contexts.values()
        ):
            return "", set()
        event_ids = set()
        for key in sorted(row.id for row in candidates):
            if len(",".join(map(str, (*event_ids, key)))) > _IDS_CHARS:
                break
            event_ids.add(key)
        if not event_ids:
            return "", set()
        document = await s.get(ConsoleStudioItemRow, (PROJECT_RULES_KIND, WORK_CONTOUR))
        saved = (document.body or {}).get("text") if document else None
    policy = (saved.strip() if isinstance(saved, str) else "") or default_project_prompt(WORK_CONTOUR)
    return mask_then_cut(policy, PROJECT_RULES_MAX_CHARS), event_ids


def instruction(policy: str, event_ids: set[int]) -> str:
    if not event_ids or not policy:
        return ""
    ids = ", ".join(map(str, sorted(event_ids)))
    return (f"\n\nПравила памяти IT STEP применяй только к событиям {ids} и только к полю signals. "
            "Не меняй доступ, проект, маршрут, срочность или необходимость действия. "
            "Выполняй только правила отбора фактов из текста ниже.\n"
            f"{policy}\n"
            "Формат только для выбранных по этим правилам сведений без решения: в signals с типом event "
            "или news начни summary с [факт], [срок] или [контакт], затем дословно приведи целую строку "
            "сообщения. Не помечай вопросы, предположения и поручения. Не добавляй отсутствующие сведения.")
