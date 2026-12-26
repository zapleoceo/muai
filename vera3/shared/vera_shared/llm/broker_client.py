"""Thin Vera ↔ AIbroker client: ответ чата.

When BROKER_URL is set, Vera's chat() and embed() route here instead of
talking to providers directly. Broker handles key selection, cost guard,
fallback chain, and per-key cooldowns. We just pass capability + content.

Same signature/return as the legacy client so callers don't change.

Соседние модули: соединение и сроки — `broker_conn`, POST и отказ — `broker_post`,
задание и опрос — `broker_job_calls` и `broker_jobs`, векторы — `broker_embed`,
учёт расхода — `broker_usage`, отказы — `broker_errors`.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from vera_shared.llm.agent_registry import prepare_payload
from vera_shared.llm.broker_conn import _client
from vera_shared.llm.broker_errors import BrokerJobCancelled, BrokerJobErrored, BrokerJobGone
from vera_shared.llm.broker_job_calls import _poll_job, _send_job, _submit_job

log = logging.getLogger(__name__)

# submit+poll (/v1/jobs) client-side ceiling — matches the old sync
# BROKER_TIMEOUT_S (120s/2min), same expectation callers had before the
# migration. Broker itself marks a job 'error' (timeout) after ~20 min
# server-side; this is a tighter client-side bound on top of that.
JOB_POLL_DEADLINE_S = float(os.environ.get("BROKER_JOB_DEADLINE_S", "120"))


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
