"""Single-event and group-batch LLM triage calls, plus embedding batching.

These raise on failure (timeout, malformed JSON, LLMCallFailed) — callers
(concurrency.py) are responsible for catching and mapping to a
pending/error status.
"""
from __future__ import annotations

import json
import logging
import re
from collections import Counter
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.models import EventRow
from vera_shared.knowledge.work_quotes import mark_quotes
from vera_shared.knowledge.work_scope import WORK_MEMORY
from vera_shared.llm.broker_client import JOB_POLL_DEADLINE_S
from vera_shared.llm.broker_errors import (
    BrokerJobCancelled,
    BrokerJobErrored,
    BrokerJobGone,
)
from vera_shared.llm.circuit import llm_cooldown_remaining_s
from vera_shared.llm.client import LLMCallFailed, LLMJobPending, chat_async, embed
from vera_shared.llm.queue_route import TRIAGE_QUEUE
from vera_shared.timeutil import utc_naive_now

from brain_triage import work_memory
from brain_triage.claim import is_live
from brain_triage.owner_context import load_owner_context
from brain_triage.postprocess import postprocess_triage
from brain_triage.prompts import build_batch_prompt, build_single_prompt
from brain_triage.saved_rules import saved_rules
from brain_triage.schemas import TRIAGE_BATCH_JSON_SCHEMA, TRIAGE_JSON_SCHEMA

log = logging.getLogger(__name__)

# chat:fast — дешёвый дефолт; chat:smart — бесплатный фолбэк того же класса
# (замер 2026-07-20: sambanova/DeepSeek-V3.2, $0). Раньше триаж стоял на
# chat:fast и полностью замирал на ~5ч/сутки, когда бесплатный дневной лимит
# chat:fast исчерпывался. Теперь при капе он переключается на chat:smart.
TRIAGE_CAPABILITIES = ("chat:fast", "chat:smart")


async def resolve_triage_capability() -> str | None:
    """Первая triage-ёмкость с закрытым circuit'ом, иначе None (обе капнуты)."""
    for cap in TRIAGE_CAPABILITIES:
        if await llm_cooldown_remaining_s(cap) <= 0:
            return cap
    return None


def _strip_markdown_fence(text: str) -> str:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    return text


def _parse_json_object(response_text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(response_text)
    except json.JSONDecodeError:
        # Попытка вытащить JSON из текста (LLM иногда добавляет prefix/suffix)
        match = re.search(r"\{.*\}", response_text, re.DOTALL)
        if not match:
            raise
        parsed = json.loads(match.group(0))
    return parsed


def usable_importance(answer: dict[str, Any]) -> int | None:
    """The importance as an integer from 0 to 100; "75" and 75.0 count, anything else is None.
    A string or null in the column breaks the write of the whole claimed batch, and the batch is paid for again."""
    value = answer.get("importance")
    if (isinstance(value, str) and re.fullmatch(r"\s*[0-9]{1,3}\s*", value)) or (
            isinstance(value, float) and value.is_integer()):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 100 else None


async def _request(rows: list[EventRow], messages: list[dict[str, str]], *, request_scope: set[int] | None = None,
                   **params: Any) -> tuple[str, dict[str, Any], set[int]]:
    job, scoped = work_memory.pending_job(rows)
    if job is None:
        messages[0]["content"] += await saved_rules(rows)
        try:
            guidance, scoped = await work_memory.guidance(rows)
        except SQLAlchemyError as exc:
            log.warning("Work memory guidance unavailable: %s", type(exc).__name__)
        else:
            instruction = work_memory.instruction(guidance, scoped)
            if instruction:
                messages[0]["content"] += instruction
            else:
                scoped = set()
    else:
        params["resume_job_id"] = job
        if scoped:
            params["resume_only"] = True
    if request_scope is not None:
        # The caller also needs the original scope if parsing or the Broker call fails.
        request_scope.update(scoped)
    try:
        response, meta = await chat_async(messages=messages, **params)
    except LLMJobPending as error:
        if scoped:
            raise work_memory.retain_scope(error, scoped) from None
        raise
    except LLMCallFailed as error:
        if scoped and isinstance(error.__cause__, (BrokerJobGone, BrokerJobErrored, BrokerJobCancelled)):
            raise work_memory.ScopedJobStopped("Задание триажа IT STEP потеряно или остановлено Брокером") from None
        if job is not None and scoped:
            raise LLMJobPending(job, rows[0].triage_error) from None  # keep the same receipt through an outage
        raise
    return response, meta, scoped


def _scope(result: dict[str, Any], scoped: set[int], event_id: int | None = None) -> None:
    mark_quotes(result, event_id in scoped and result.get("project") == "itstep")
    result.pop(WORK_MEMORY, None)
    if not scoped:
        return
    # The whole response shared the guidance, including results outside the candidate IDs.
    if result.get("project") == "itstep":
        result[WORK_MEMORY] = True
    else:
        result["signals"] = []


async def triage_one(event_row: EventRow, *, request_scope: set[int] | None = None) -> dict[str, Any] | None:
    """Триаж одного события. Возвращает metadata."""
    response_text, meta, scoped = await _request(
        [event_row], build_single_prompt(event_row, await load_owner_context()),
        request_scope=request_scope,
        capability=await resolve_triage_capability() or "chat:fast",
        queue=TRIAGE_QUEUE,
        long_poll=True,
        poll_deadline_s=JOB_POLL_DEADLINE_S,  # раньше внешнего предела: номер ждущего задания не теряется
        response_format=TRIAGE_JSON_SCHEMA,
        max_tokens=1500,
        temperature=0.3,
        interactive=is_live(event_row),   # очередь Брокера: живое раньше рассылок и архива
        workflow="triage", agent="triage",
        event_id=event_row.id,
    )

    parsed = _parse_json_object(_strip_markdown_fence(response_text))

    # Если LLM вернул не dict (массив, строку) — ошибка
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    if (importance := usable_importance(parsed)) is None:
        raise ValueError("importance is not an integer from 0 to 100")
    parsed["importance"] = importance

    parsed = postprocess_triage(
        parsed, event_row.source, event_row.metadata_, content=event_row.content_text or "",
    )
    _scope(parsed, scoped, event_row.id)
    parsed["triaged_by_provider"] = meta.get("provider")
    parsed["triaged_by_model"] = meta.get("model")
    parsed["triaged_at"] = utc_naive_now().isoformat()
    return parsed


async def triage_group_batch(
    rows: list[EventRow], *, request_scope: set[int] | None = None,
) -> dict[int, dict[str, Any] | None]:
    """Триаж ОДНОГО batch'а (≤TRIAGE_GROUP_BATCH_SIZE) групповых сообщений
    ОДНИМ LLM-вызовом. Возвращает {event_id: metadata|None} — None для
    событий, которых LLM не вернула (партиальный ответ, обрезка). Решение
    о повторе для них принимает вызывающий код по области исходного запроса.

    Все rows должны быть из одного вызова (общий workflow='triage', общий
    event_id = id первого события — для usage_log/cost-трейсинга; broker не
    поддерживает multi-event_id на один call).
    """
    if not rows:
        return {}
    response_text, meta, scoped = await _request(
        rows, build_batch_prompt(rows, await load_owner_context()),
        request_scope=request_scope,
        capability=await resolve_triage_capability() or "chat:fast",
        queue=TRIAGE_QUEUE,
        long_poll=True,
        poll_deadline_s=JOB_POLL_DEADLINE_S,  # раньше внешнего предела: номер ждущего задания не теряется
        response_format=TRIAGE_BATCH_JSON_SCHEMA,
        max_tokens=350 * len(rows) + 500,
        temperature=0.3,
        interactive=any(is_live(r) for r in rows),
        workflow="triage", agent="triage-batch", template_vars={"n": len(rows)},
        event_id=rows[0].id,
    )

    parsed = _parse_json_object(_strip_markdown_fence(response_text))

    if not isinstance(parsed, dict) or not isinstance(parsed.get("results"), list):
        raise ValueError(f"Expected {{'results': [...]}}, got {type(parsed).__name__}")

    by_id: dict[int, dict[str, Any]] = {}
    row_by_id = {r.id: r for r in rows}
    # Номер повторился: к какому событию относится запись, неизвестно. Оно разберётся одно.
    ids = Counter(item["event_id"] for item in parsed["results"]
                  if isinstance(item, dict) and type(item.get("event_id")) is int)
    for item in parsed["results"]:
        if not isinstance(item, dict):
            continue
        eid = item.get("event_id")
        if type(eid) is not int or eid not in row_by_id or ids[eid] > 1:
            continue  # LLM выдумала или повторила event_id
        if (importance := usable_importance(item)) is None:
            continue  # негодная запись: событие разберётся одно, остальные из пачки не страдают
        item["importance"] = importance
        item.pop("event_id", None)
        item = postprocess_triage(
            item, row_by_id[eid].source, row_by_id[eid].metadata_,
            content=row_by_id[eid].content_text or "",
        )
        _scope(item, scoped, eid)
        item["triaged_by_provider"] = meta.get("provider")
        item["triaged_by_model"] = meta.get("model")
        item["triaged_at"] = utc_naive_now().isoformat()
        by_id[eid] = item

    # Keep an explicit outcome for every event, even when the response is partial.
    return {r.id: by_id.get(r.id) for r in rows}


async def _embed_batch(texts: list[str]) -> list[list[float] | None]:
    """Один Voyage-запрос на N текстов."""
    if not texts:
        return []
    try:
        vectors = await embed(texts)
        if len(vectors) != len(texts):
            log.warning("Embed mismatch: got %d, expected %d", len(vectors), len(texts))
            return [None] * len(texts)
        return vectors
    except Exception as e:
        log.warning("Batch embed failed: %s", e)
        return [None] * len(texts)
