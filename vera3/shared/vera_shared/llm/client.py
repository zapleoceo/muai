"""LLM client — broker-only.

Все LLM-вызовы Vera идут через AIbroker (https://aib.zapleo.com). Broker
сам делает routing, выбор ключа, cost guard, cooldown'ы и retry. Vera
просто отдаёт `messages + capability`.

У Веры нет собственных LLM-ключей — таблица `tokens` удалена (миграция
008). Управление ключами целиком в дашборде брокера. Алерт о падении
брокера присылает `vera3-monitor.sh` через Telegram через ~10 минут.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from vera_shared.llm.broker_client import chat_async_via_broker, chat_via_broker
from vera_shared.llm.broker_conn import broker_enabled
from vera_shared.llm.broker_embed import embed_via_broker
from vera_shared.llm.broker_errors import BrokerCallFailed, BrokerJobPending
from vera_shared.llm.queue_route import is_queue_absent, mark_absent
from vera_shared.llm.redact_boundary import redact_embed_input, redact_messages
from vera_shared.llm.routing import Capability

log = logging.getLogger(__name__)


class LLMCallFailed(Exception):
    """Broker не ответил или вернул не-2xx после всех попыток."""


class LLMJobPending(LLMCallFailed):
    """Дедлайн опроса вышел, а брокер джобу ещё считает. `job_id` — чтобы
    вызывающий на следующей попытке вернулся за результатом, а не отправил
    тот же payload заново."""

    def __init__(self, job_id: int | str, message: str):
        self.job_id = job_id
        super().__init__(message)


class LLMCoolingDown(LLMCallFailed):
    """Circuit breaker открыт: бюджет/пул этой capability исчерпан — вызов
    отклонён мгновенно, без создания джобы в брокере. Наследует LLMCallFailed,
    чтобы существующие except-ветки продолжали работать."""

    def __init__(self, capability: str, remaining_s: float):
        self.capability = capability
        self.remaining_s = remaining_s
        super().__init__(
            f"LLM circuit open for {capability}: cooling down "
            f"{remaining_s:.0f}s more (budget cap / no provider / broker outage)"
        )


def _require_broker() -> None:
    if not broker_enabled():
        raise LLMCallFailed(
            "BROKER_URL or BROKER_PROJECT_KEY not set — "
            "Vera runs in broker-only mode now (see vera3/docs/llm-broker.md)."
        )


async def _circuit_precheck(capability: str) -> None:
    from vera_shared.llm.circuit import llm_cooldown_remaining_s
    try:
        remaining = await llm_cooldown_remaining_s(capability)
    except Exception:  # noqa: BLE001 — breaker fail-open: сбой чтения кулдауна не блокирует вызов
        log.debug("circuit precheck failed", exc_info=True)
        return
    if remaining > 0:
        raise LLMCoolingDown(capability, remaining)


async def _circuit_note(capability: str, error: Exception) -> None:
    from vera_shared.llm.circuit import note_llm_failure
    try:
        # Причина — по коду и статусу ответа Брокера; текст остаётся запасным путём.
        await note_llm_failure(capability, str(error), code=getattr(error, "code", None),
                               status=getattr(error, "status", None))
    except Exception:  # noqa: BLE001 — учёт кулдауна не должен маскировать ошибку вызова
        log.debug("circuit note failed", exc_info=True)


async def _circuit_reset(capability: str) -> None:
    from vera_shared.llm.circuit import reset_llm_cooldown
    try:
        await reset_llm_cooldown(capability)
    except Exception:  # noqa: BLE001
        log.debug("circuit reset failed", exc_info=True)


async def chat(
    messages: list[dict[str, Any]],
    *,
    capability: Capability = "chat:fast",
    response_format: dict | None = None,
    max_tokens: int = 2000,
    temperature: float = 0.7,
    workflow: str | None = None,
    agent: str | None = None,
    template_vars: dict[str, Any] | None = None,
    event_id: int | None = None,
    redact_input: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Chat-completion через брокер. Бросает LLMCallFailed при провале брокера —
    вызывающий код (триаж, бот) сам решает, что делать (ретрай / pending).
    При открытом circuit breaker (кап бюджета) — мгновенный LLMCoolingDown."""
    _require_broker()
    await _circuit_precheck(capability)
    try:
        result = await chat_via_broker(
            messages=redact_messages(messages) if redact_input else messages,
            capability=capability,
            response_format=response_format,
            max_tokens=max_tokens,
            temperature=temperature,
            workflow=workflow, agent=agent, template_vars=template_vars, redact_input=redact_input,
            event_id=event_id,
        )
    except BrokerCallFailed as e:
        await _circuit_note(capability, e)
        raise LLMCallFailed(f"broker call failed: {e}") from e
    await _circuit_reset(capability)
    return result


async def chat_async(
    messages: list[dict[str, Any]],
    *,
    capability: Capability = "chat:fast",
    response_format: dict | None = None,
    max_tokens: int = 2000,
    temperature: float = 0.7,
    workflow: str | None = None,
    agent: str | None = None,
    template_vars: dict[str, Any] | None = None,
    event_id: int | None = None,
    poll_deadline_s: float | None = None,
    resume_job_id: int | str | None = None,
    resume_only: bool = False,
    free_only: bool = False,
    interactive: bool = False,
    long_poll: bool = False,
    redact_input: bool = True,
    queue: str | None = None,
    require_queue: bool = False,
    no_shell: bool = False,
    on_submitted: Callable[[int | str, str], Awaitable[None]] | None = None,
    idempotency_key: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Same contract as chat(), submit+poll (/v1/jobs) instead of holding a
    connection open — a slow provider delays the poll loop, not the caller.
    Additive: chat() keeps working unchanged. See docs/llm-broker.md.
    `poll_deadline_s` — per-call ожидание очереди (фоновые задачи, напр.
    ярлыки кластеров, могут ждать занятый free-пул дольше дефолтных 120с).
    `resume_job_id` — вернуться за результатом джобы из прошлого
    LLMJobPending вместо повторной отправки.
    `resume_only` — не создавать замену, если исходная джоба потеряна или завершилась ошибкой.
    `long_poll` — забрать ответ сразу, как он готов: Брокер держит запрос открытым, приоритет задания прежний.
    `on_submitted` — сохранить id джобы сразу после отправки, до первого опроса.
    `idempotency_key` — повтор отправки с тем же ключом вернёт прежнюю джобу, а не создаст вторую.
    `require_queue` — только эта очередь, без отката на capability; circuit тогда свой, у очереди.
    При открытом circuit breaker — мгновенный LLMCoolingDown."""
    _require_broker()
    route = queue if require_queue and queue else capability
    await _circuit_precheck(route)
    try:
        result = await chat_async_via_broker(
            messages=redact_messages(messages) if redact_input else messages,
            capability=capability,
            response_format=response_format,
            max_tokens=max_tokens,
            temperature=temperature,
            workflow=workflow, agent=agent, template_vars=template_vars, redact_input=redact_input,
            event_id=event_id,
            poll_deadline_s=poll_deadline_s,
            resume_job_id=resume_job_id,
            free_only=free_only,
            interactive=interactive,
            queue=queue,
            **({"long_poll": True} if long_poll else {}),
            **({"resume_only": True} if resume_only else {}),
            **({"no_shell": True} if no_shell else {}),
            **({"on_submitted": on_submitted} if on_submitted else {}),
            **({"idempotency_key": idempotency_key} if idempotency_key else {}),
            **({"require_queue": True} if require_queue else {}),
        )
    except BrokerJobPending as e:
        # Не авария пула — брокер работает, просто медленно. Circuit не
        # трогаем (иначе один долгий vision закрывал бы capability на 30 мин).
        raise LLMJobPending(e.job_id, f"broker async call failed: {e}") from e
    except BrokerCallFailed as e:
        if require_queue and queue and is_queue_absent(e.status, str(e), e.refusal):
            mark_absent(queue)
        else:
            await _circuit_note(route, e)
        raise LLMCallFailed(f"broker async call failed: {e}") from e
    await _circuit_reset(route)
    return result


async def embed(text: str | list[str], *, redact_input: bool = True) -> list[list[float]]:
    """Voyage embedding через брокер. str → [str] (НЕ итерируем по char).
    Circuit breaker как у chat — embed-пул тоже бывает капнут."""
    _require_broker()
    if isinstance(text, list) and not text:
        return []
    await _circuit_precheck("embed")
    try:
        result = await embed_via_broker(redact_embed_input(text) if redact_input else text)
    except BrokerCallFailed as e:
        await _circuit_note("embed", e)
        raise LLMCallFailed(f"broker embed failed: {e}") from e
    await _circuit_reset("embed")
    return result


# Compat shim: старый код мог импортировать close_http_client из этого модуля,
# но HTTP-клиент теперь живёт в broker_client. Закрытие — там же.
async def close_http_client() -> None:
    from vera_shared.llm import broker_conn as _bc

    if _bc._http is not None:
        await _bc._http.aclose()
        _bc._http = None
