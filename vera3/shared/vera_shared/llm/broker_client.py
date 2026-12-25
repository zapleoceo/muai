"""Thin Vera ↔ AIbroker client.

When BROKER_URL is set, Vera's chat() and embed() route here instead of
talking to providers directly. Broker handles key selection, cost guard,
fallback chain, and per-key cooldowns. We just pass capability + content.

Same signature/return as the legacy client so callers don't change.

Отказы — `broker_errors`, цикл опроса джобы — `broker_jobs`; имена
реэкспортируются отсюда. Конфиг, общий HTTP-клиент и зеркало в usage_log
остаются здесь: тесты подменяют их как атрибуты этого модуля.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from vera_shared.db.engine import get_session
from vera_shared.db.models import UsageLogRow
from vera_shared.llm.agent_registry import get_agent, prepare_payload
from vera_shared.llm.broker_errors import (
    LOCAL_POOL,
    NETWORK,
    UNREACHABLE,
    BrokerCallFailed,
    BrokerJobCancelled,
    BrokerJobErrored,
    BrokerJobGone,
    BrokerJobPending,
    _short,
)
from vera_shared.llm.broker_jobs import poll_job
from vera_shared.llm.queue_route import is_queue_absent, mark_absent, queue_usable
from vera_shared.llm.usage_receipts import usage_fields, usage_meter

__all__ = [
    "BrokerCallFailed",
    "BrokerJobCancelled",
    "BrokerJobErrored",
    "BrokerJobGone",
    "BrokerJobPending",
    "_short",
    "broker_enabled",
    "chat_async_via_broker",
    "chat_via_broker",
    "embed_via_broker",
    "time",
]

log = logging.getLogger(__name__)

BROKER_URL = os.environ.get("BROKER_URL", "").rstrip("/")
BROKER_PROJECT_KEY = os.environ.get("BROKER_PROJECT_KEY", "")
# Сроки HTTP раздельно. Один общий срок 120 с держал вызов к недоступному хосту
# две минуты. Соединение — 5 с; чтение (env BROKER_TIMEOUT_S) длиннее длинного
# опроса LONG_POLL_S (10 с); запись — отправка тела с фото.
BROKER_CONNECT_TIMEOUT_S = 5.0
BROKER_WRITE_TIMEOUT_S = 30.0
BROKER_TIMEOUT_S = float(os.environ.get("BROKER_TIMEOUT_S", "60"))
BROKER_POOL_TIMEOUT_S = 10.0
# /v1/embed отвечает в том же запросе, а Брокер перебирает до пяти ключей по 60 с:
# оборвать на 60-й секунде значит бросить оплаченный ответ второго ключа.
BROKER_EMBED_TIMEOUT_S = max(120.0, BROKER_TIMEOUT_S)
# Столько раз отправка задания повторяется после обрыва связи; правила — `_send_job`.
SUBMIT_RETRIES = 1
SUBMIT_RETRY_PAUSE_S = 0.5
# submit+poll (/v1/jobs) client-side ceiling — matches the old sync
# BROKER_TIMEOUT_S (120s/2min), same expectation callers had before the
# migration. Broker itself marks a job 'error' (timeout) after ~20 min
# server-side; this is a tighter client-side bound on top of that.
JOB_POLL_DEADLINE_S = float(os.environ.get("BROKER_JOB_DEADLINE_S", "120"))


def broker_enabled() -> bool:
    return bool(BROKER_URL and BROKER_PROJECT_KEY)


_embed_model = ""

# Shared httpx client — TLS handshake reuse for performance
_http: httpx.AsyncClient | None = None
_http_lock = asyncio.Lock()


async def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        async with _http_lock:
            # double-check: пока ждали лок, другая корутина могла уже создать
            if _http is None:
                _http = httpx.AsyncClient(
                    timeout=_timeouts(),
                    headers={"X-Project-Key": BROKER_PROJECT_KEY},
                )
    return _http


def _timeouts(read: float | None = None) -> httpx.Timeout:
    return httpx.Timeout(connect=BROKER_CONNECT_TIMEOUT_S, read=read or BROKER_TIMEOUT_S,
                         write=BROKER_WRITE_TIMEOUT_S, pool=BROKER_POOL_TIMEOUT_S)


async def _log_usage(meta: dict[str, Any], workflow: str | None,
                     event_id: int | None, capability: str | None) -> None:
    """Mirror broker's response into Vera's usage_log so dashboard works."""
    try:
        async with get_session() as s:
            s.add(UsageLogRow(
                # .get(key, default) only falls back when the KEY is absent —
                # broker responses seen under concurrent load can have the
                # key present with an explicit null (job raced/errored
                # mid-write), which .get() would pass straight through as
                # None into a NOT NULL column. `or` catches both cases.
                provider=meta.get("provider") or "broker",
                model=meta.get("model") or "",
                capability=capability or "",
                tokens_in=int(meta.get("tokens_in") or 0),
                tokens_out=int(meta.get("tokens_out") or 0),
                cost_usd=float(meta.get("cost_usd") or 0),
                latency_ms=int(meta.get("latency_ms") or 0),
                success=True,
                meter=meta.get("meter") or usage_meter(meta),
                receipt_key=meta.get("receipt_key"),
                workflow=workflow or "",
                event_id=event_id,
                request_id=(str(rid) if (rid := meta.get("request_id")) is not None else None),
                key_label=meta.get("key_label"),
            ))
    except Exception as e:
        log.warning("usage_log write failed: %s", type(e).__name__)


def _refusal(r: httpx.Response) -> dict | None:
    """The `error` object of a structured broker refusal, or None when the body has none."""
    try:
        error = r.json().get("error")
    except (ValueError, AttributeError):
        return None
    return error if isinstance(error, dict) else None


async def _post(c: httpx.AsyncClient, path: str, params: dict[str, str],
                payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
    headers = {}
    options: dict[str, Any] = {}
    if path == "/v1/embed":
        options["timeout"] = _timeouts(BROKER_EMBED_TIMEOUT_S)
        entry = await get_agent("embedding", runtime=True)
        version = str(entry["version"])
        headers = {"X-Agent-Id": entry["id"], "X-Prompt-Version": version}
        # Metadata is for the Broker. Embedding models must continue to see exactly the same input.
        payload = {**payload, "metadata": {"agent": entry["id"], "prompt_version": version,
                                           "context": entry["name"], "task": entry["prompt"]}}
    elif path == "/v1/jobs":
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        labels = payload.get("labels") or {}
        if not labels.get("agent") or not labels.get("prompt_version"):
            raise ValueError("Anonymous broker jobs are not allowed")
    try:
        r = await c.post(f"{BROKER_URL}{path}", params=params, json=payload, headers=headers, **options)
    except Exception as e:
        # Хост не ответил за срок соединения — запрос не ушёл. Прочий сбой связи мог
        # оборвать уже принятый запрос; текст сообщения — без тела запроса. Нехватку своих соединений
        # от сбоя Брокера отличает код: триаж читает только текст и возвращает событие без траты попытки.
        code = (UNREACHABLE if isinstance(e, httpx.ConnectTimeout)
                else LOCAL_POOL if isinstance(e, httpx.PoolTimeout)
                else NETWORK if isinstance(e, httpx.TransportError) else None)
        raise BrokerCallFailed(f"broker network: {e}", code=code) from e
    if r.status_code >= 400:
        raise BrokerCallFailed(f"broker {r.status_code}: {_short(r.text)}", r.status_code,
                               _refusal(r))
    return r.json()


def _chat_payload(messages: list[dict[str, Any]], max_tokens: int, temperature: float,
                  workflow: str | None, model: str | None,
                  response_format: dict[str, Any] | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "workflow": workflow,
    }
    if model:
        payload["model"] = model
    if response_format:
        payload["response_format"] = response_format
    return payload


def _count(value: Any) -> int:
    """Счётчик токенов из ответа Брокера: мусор или отрицательное — 0, а не падение вызова."""
    try:
        return max(0, int(float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _chat_meta(data: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": data.get("provider"),
        "model": data.get("model"),
        "tokens_in": data.get("tokens_in", 0),
        "tokens_out": data.get("tokens_out", 0),
        "cost_usd": data.get("cost_usd") or 0.0,
        "latency_ms": data.get("latency_ms", 0),
        "request_id": data.get("request_id"),
        "key_label": data.get("key_label"),
        # подмножество tokens_in, прочитанное из кеша провайдера и записанное в него (B1)
        "cache_read_tokens": _count(data.get("cache_read_tokens")),
        "cache_write_tokens": _count(data.get("cache_write_tokens")),
    }


async def chat_via_broker(
    *,
    messages: list[dict[str, Any]],
    capability: str = "chat:fast",
    response_format: dict[str, Any] | None = None,
    max_tokens: int = 1024,
    temperature: float = 0.5,
    workflow: str | None = None,
    agent: str | None = None,
    template_vars: dict[str, Any] | None = None,
    redact_input: bool = False,
    event_id: int | None = None,
    model: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compatibility wrapper. The Broker accepts new chat requests through the jobs API."""
    return await chat_async_via_broker(
        messages=messages, capability=capability, response_format=response_format, max_tokens=max_tokens,
        temperature=temperature, workflow=workflow, agent=agent, template_vars=template_vars,
        redact_input=redact_input, event_id=event_id, model=model,
    )


async def chat_async_via_broker(
    *,
    messages: list[dict[str, Any]],
    capability: str = "chat:fast",
    response_format: dict[str, Any] | None = None,
    max_tokens: int = 1024,
    temperature: float = 0.5,
    workflow: str | None = None,
    agent: str | None = None,
    template_vars: dict[str, Any] | None = None,
    redact_input: bool = False,
    event_id: int | None = None,
    model: str | None = None,
    poll_deadline_s: float | None = None,
    resume_job_id: int | str | None = None,
    resume_only: bool = False,
    on_submitted: Callable[[int | str, str], Awaitable[None]] | None = None,
    free_only: bool = False,
    interactive: bool = False,
    long_poll: bool = False,
    queue: str | None = None,
    require_queue: bool = False,
    idempotency_key: str | None = None,
    expected_prompt_version: str | None = None,
    no_shell: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Submit+poll against /v1/jobs — same request/response contract as
    chat_via_broker, but never holds the connection open. A slow provider can
    only delay the poll loop, not 504 the caller. See docs/llm-broker.md.

    `poll_deadline_s` — per-call ceiling override (default env
    BROKER_JOB_DEADLINE_S): фоновые задачи (ярлыки кластеров) могут ждать
    занятый free-пул дольше интерактивных. Не задан — ждём не меньше `wait_s`, который
    Брокер называет для цепочки агента при постановке.
    `long_poll` — ждать ответ внутри запроса; приоритет задания, в отличие от `interactive`, не меняет.
    `resume_job_id` — джоба, оставшаяся у брокера после прошлого
    BrokerJobPending: опросить её, а не отправлять payload заново.
    resume_only — только опрос указанного ID, без замены при ошибке или потере.
    on_submitted — сохранить ID и версию промпта после POST, до первого опроса.
    `require_queue` — использовать только указанный маршрут, без отката на capability.
    `idempotency_key` — уходит Брокеру, только если его дал вызывающий. Без ключа Брокер сам возвращает
    такое же незавершённое задание (30 минут); случайный ключ отключил бы это, и каждый повтор
    вызывающего после BrokerJobPending стал бы новым платным заданием.
    """
    if idempotency_key is not None and not idempotency_key:
        raise ValueError("Idempotent submission requires a key")
    if resume_only and resume_job_id is None:
        raise ValueError("A resume-only poll needs a broker job")
    if require_queue and (not queue or model):
        raise ValueError("A required broker queue needs its name and cannot pin a model")
    payload = _chat_payload(messages, max_tokens, temperature, workflow, model,
                            response_format)
    if no_shell:
        payload["no_shell"] = True
    if interactive:
        payload["priority"] = "interactive"
    if free_only:
        payload["key_tier"] = "free"
    ceiling = poll_deadline_s if poll_deadline_s else JOB_POLL_DEADLINE_S
    c = await _client()

    # Возобновление: джоба уже была отправлена в прошлый раз, и клиент
    # сдался по своему дедлайну, а брокер её досчитывал. Опрашиваем ЕЁ, а не
    # шлём заново — иначе модель считает то же самое второй раз (12.09.2026:
    # три vision-джобы по 25 минут в очереди брокера, все три пересчитаны).
    # 404 = брокер уже удалил результат (ретенция) — тогда честная переотправка.
    # Так же и `error`: возобновлять стоит только живую джобу. Упавшая
    # старая джоба отдавала бы свой давний «no provider» мгновенно и на КАЖДОЙ
    # попытке — 13.09.2026 одна такая (484699) дважды открыла circuit vision
    # на 30 минут для всех фото. Её провал уже учтён, вердикт выносит свежая.
    if resume_job_id is not None:
        try:
            return await _poll_job(c, resume_job_id, ceiling=ceiling, poll_after_s=2.0,
                                   workflow=workflow, event_id=event_id,
                                   capability=capability, agent=agent, long_poll=long_poll)
        except (BrokerJobGone, BrokerJobErrored, BrokerJobCancelled) as e:
            # Without a key the caller never asked for a replacement of a job somebody cancelled.
            if resume_only or (isinstance(e, BrokerJobCancelled) and not idempotency_key):
                raise
            log.info("job %s not resumable (%s) — resubmitting", resume_job_id, type(e).__name__)
            if idempotency_key and not isinstance(e, BrokerJobGone):
                # The old key would return the dead job. This one is the same for every worker that repeats the step.
                idempotency_key = f"{idempotency_key}.{resume_job_id}"

    if not agent:
        raise ValueError("A named Vera agent is required")
    payload = await prepare_payload(agent, payload, template_vars=template_vars, redact_input=redact_input)
    if expected_prompt_version is not None and payload["labels"]["prompt_version"] != expected_prompt_version:
        raise ValueError("Agent prompt changed before submission")
    if require_queue and queue:
        job = await _send_job(c, {"queue": queue}, payload, idempotency_key)
    else:
        job = await _submit_job(c, capability, queue if not model else None, payload,
                                idempotency_key=idempotency_key)
    if on_submitted is not None:
        await on_submitted(job["job_id"], payload["labels"]["prompt_version"])
    if not poll_deadline_s:
        # Цепочка агента может идти дольше общего потолка: уйти раньше значит потерять ответ последней модели.
        ceiling = max(ceiling, float(job.get("wait_s") or 0))
    return await _poll_job(c, job["job_id"], ceiling=ceiling,
                           poll_after_s=float(job.get("poll_after_s") or 2), interactive=interactive,
                           long_poll=long_poll,
                           workflow=workflow, event_id=event_id, capability=capability, agent=agent)


async def _send_job(c: httpx.AsyncClient, params: dict[str, str], payload: dict[str, Any],
                    key: str | None, *, derive_on_conflict: bool = False) -> dict[str, Any]:
    """POST /v1/jobs. Обрыв связи — тот же запрос ещё раз, не больше SUBMIT_RETRIES.

    С ключом повтор всегда вернёт то же задание. Без ключа Брокер вернёт его, пока оно не завершено;
    если задание успело закончиться за паузу SUBMIT_RETRY_PAUSE_S, повтор создаст второе.
    Поэтому ReadTimeout без ключа не повторяется: за срок чтения задание, скорее всего, уже посчитано.

    После повтора 409 не значит «ключ занят другим запросом»: задание могло быть принято
    первой попыткой, поэтому производный ключ тогда не берётся — отказ уходит вызывающему.
    """
    retries = 0
    while True:
        try:
            return await _post(c, "/v1/jobs", params, payload, idempotency_key=key)
        except BrokerCallFailed as e:
            repeatable = e.code == NETWORK and (key or not isinstance(e.__cause__, httpx.ReadTimeout))
            if repeatable and retries < SUBMIT_RETRIES:
                retries += 1
                log.info("job submit connection lost (%s) — repeating the same request", type(e.__cause__).__name__)
                await asyncio.sleep(SUBMIT_RETRY_PAUSE_S)
                continue
            if not (key and derive_on_conflict and e.status == 409 and not retries):
                raise
            break
    # The prompt or the route changed since the first submit, so its job is not the answer to this request.
    log.info("idempotency key already used for another payload — submitting under a derived key")
    return await _send_job(c, params, payload, f"{key}.changed")


async def _submit_job(c: httpx.AsyncClient, capability: str, queue: str | None,
                      payload: dict[str, Any], *, idempotency_key: str | None = None) -> dict[str, Any]:
    async def post(params: dict[str, str]) -> dict[str, Any]:
        return await _send_job(c, params, payload, idempotency_key, derive_on_conflict=True)

    if queue and queue_usable(queue):
        try:
            return await post({"queue": queue})
        except BrokerCallFailed as e:
            if not is_queue_absent(e.status, str(e), e.refusal):
                raise
            mark_absent(queue)
            log.info("queue %s absent on broker (HTTP %s) — falling back to %s", queue,
                     e.status, capability)
    return await post({"capability": capability})


async def _poll_job(c: httpx.AsyncClient, job_id: int | str, *, ceiling: float,
                    poll_after_s: float, workflow: str | None, event_id: int | None,
                    capability: str, interactive: bool = False, agent: str | None = None,
                    long_poll: bool = False) -> tuple[str, dict[str, Any]]:
    data = await poll_job(c, BROKER_URL, job_id, ceiling=ceiling, poll_after_s=poll_after_s,
                          interactive=interactive, long_poll=long_poll)
    meta = _chat_meta(data)
    receipt = f"job:{job_id}" if type(job_id) is int and 0 < job_id < 2**63 else None
    await _log_usage({**meta, "meter": usage_meter(data, agent=agent), "receipt_key": receipt,
                      "latency_ms": usage_fields(data)["latency_ms"]},
                     workflow, event_id, capability)
    return data.get("text", ""), meta


async def embed_via_broker(texts: str | list[str]) -> list[list[float]]:
    """Drop-in replacement for the legacy embed()."""
    inputs = [texts] if isinstance(texts, str) else list(texts)
    data = await _post(await _client(), "/v1/embed", {"provider": "voyage"},
                       {"input": inputs})
    meta = {
        "provider": "voyage",
        "model": data.get("model"),
        "tokens_in": data.get("tokens_in", 0),
        "tokens_out": 0,
        "cost_usd": data.get("cost_usd") or 0.0,
        "latency_ms": data.get("latency_ms", 0),
        "request_id": data.get("request_id"),
        "key_label": data.get("key_label"),
    }
    global _embed_model
    _embed_model = str(data.get("model") or "")
    meter = usage_meter({"tokens_in": data.get("tokens_in"), "tokens_out": 0,
                         "key_tier": data.get("key_tier"), "billing_type": data.get("billing_type"),
                         "billed_usd": data.get("billed_usd"), "latency_ms": data.get("latency_ms"),
                         "model_served": data.get("model_served")}, agent="embedding")
    await _log_usage({**meta, "meter": meter}, "embed", None, "embedding")
    return data.get("embeddings", [])


def last_embed_model() -> str:
    """Модель последнего ответа /v1/embed в этом процессе ("" — ещё не было)."""
    return _embed_model
