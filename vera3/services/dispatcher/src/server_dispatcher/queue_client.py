"""Один вызов очереди Брокера `agent.office` на входящее (T1 §4.3, §5.2).

Три шага разных поставщиков проходит сам Брокер внутри очереди. Клиент отправляет
задание ровно один раз: ни повтора, ни отката на capability или другую очередь. Отказ по
политике или бюджету — окончательный ответ (сменой маршрута его не обходят). Текст отказа
и ответ поставщика в журнал не идут — только код исхода.

У клиента свой HTTP-клиент с ключом проекта в заголовке по умолчанию: и отправка, и опрос
задания (`GET /v1/jobs/{id}`) идут с ключом, а к brain-search ключ Брокера не уходит.
"""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from vera_shared.llm.agent_registry import prepare_payload
from vera_shared.llm.broker_errors import (
    BrokerCallFailed,
    BrokerJobErrored,
    BrokerJobGone,
    BrokerJobPending,
)
from vera_shared.llm.broker_jobs import poll_job
from vera_shared.llm.queue_route import is_queue_absent
from vera_shared.llm.usage_receipts import cache_fields, usage_fields

from server_dispatcher.verdict import RESPONSE_FORMAT

DEFAULT_QUEUE = "agent.office"
# A ceiling, not an expectation. A verdict with a ready result of 600 characters does not fit into 400 tokens,
# and a cut JSON is worthless.
MAX_TOKENS = 1000
CANCEL_TIMEOUT_S = 0.75
OUTCOMES = ("ok", "timeout", "refused_policy", "refused_budget", "queue_absent", "error")
# Точные коды и тексты Брокера: 429 {"error": "request_cap_exhausted"} и cap_message()
# в aibroker/services/llm_service.py. Подстрока «budget» ловила бы чужие ошибки.
BUDGET_ERROR_CODES = ("request_cap_exhausted",)
BUDGET_PHRASES = ("daily budget cap reached", "monthly budget cap reached")


@dataclass(frozen=True)
class QueueResult:
    outcome: str
    ms: int
    text: str = ""
    error_kind: str | None = None
    route: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=dict)
    served_model: str | None = None

    @property
    def chosen(self) -> dict[str, Any]:
        value = self.route.get("chosen")
        return value if isinstance(value, dict) else {}

    @property
    def refused(self) -> bool:
        return self.outcome in ("refused_policy", "refused_budget")


def _error_code(message: str) -> str | None:
    """Поле `error` из JSON-тела отказа, если тело — JSON-объект."""
    start = message.find("{")
    if start < 0:
        return None
    try:
        body = json.loads(message[start:])
    except ValueError:
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def classify_refusal(status: int | None, message: str) -> tuple[str, str]:
    """(исход, код ошибки) для отказа Брокера; сам текст дальше не передаётся."""
    if status == 403:
        return "refused_policy", "policy"
    if _error_code(message) in BUDGET_ERROR_CODES or any(p in message for p in BUDGET_PHRASES):
        return "refused_budget", "budget"
    if is_queue_absent(status, message):
        return "queue_absent", "queue_absent"
    if "no step answered" in message:
        return "timeout", "queue_deadline"
    return "error", f"http_{status}" if status else "broker"


def broker_http(project_key: str, transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """HTTP-клиент только для Брокера: ключ проекта стоит в каждом запросе."""
    return httpx.AsyncClient(headers={"X-Project-Key": project_key}, transport=transport)


class QueueClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, queue: str = DEFAULT_QUEUE,
                 *, cancel_pending: bool = False) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self.queue = queue
        self._cancel_pending = cancel_pending

    async def readiness_error(self) -> str | None:
        """Check this project's exact route without submitting an inference job."""
        try:
            response = await self._http.get(
                f"{self._base}/v1/queues/{quote(self.queue, safe='')}/readiness",
                params={"require_subscription": "true"}, timeout=2)
        except httpx.HTTPError:
            return "preflight_unavailable"
        if response.status_code in (401, 403):
            return "project_denied"
        if not response.is_success:
            return "preflight_unavailable"
        result = _json_object(response) or {}
        if result.get("queue") == self.queue and result.get("ready") is True:
            return None
        reason = result.get("reason")
        if reason in ("queues_off", "queue_inactive", "subscription_required",
                      "subscription_project_not_allowed", "subscription_not_configured"):
            return reason
        return "queue_unready"

    async def _cancel(self, job_id: Any) -> None:
        if self._cancel_pending and type(job_id) is int and job_id > 0:
            with suppress(httpx.HTTPError, TimeoutError):
                async with asyncio.timeout(CANCEL_TIMEOUT_S):
                    await self._http.post(f"{self._base}/v1/jobs/{job_id}/cancel",
                                          timeout=CANCEL_TIMEOUT_S)

    async def ask(self, messages: list[dict[str, str]], deadline_s: float, idem_key: str) -> QueueResult:
        started = time.monotonic()

        def spent() -> int:
            return int((time.monotonic() - started) * 1000)

        payload = {"messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0,
                   "workflow": "server-dispatcher", "priority": "interactive",
                   "response_format": RESPONSE_FORMAT}
        try:
            payload = await prepare_payload("dispatcher", payload)
            r = await self._http.post(
                f"{self._base}/v1/jobs", params={"queue": self.queue}, json=payload,
                headers={"Idempotency-Key": idem_key}, timeout=max(0.5, deadline_s))
        except httpx.TimeoutException:
            return QueueResult("timeout", spent(), error_kind="submit_timeout")
        except httpx.HTTPError as e:
            return QueueResult("error", spent(), error_kind=type(e).__name__)
        if r.status_code >= 400:
            outcome, kind = classify_refusal(r.status_code, r.text)
            return QueueResult(outcome, spent(), error_kind=kind)
        job = _json_object(r)
        if job is None:
            return QueueResult("error", spent(), error_kind="bad_response")
        if job.get("status") == "done":
            return self._done(job, spent())
        if job.get("job_id") is None:
            return QueueResult("error", spent(), error_kind="bad_response")
        try:
            time_for_poll = deadline_s - spent() / 1000
            if self._cancel_pending:
                time_for_poll -= CANCEL_TIMEOUT_S
            data = await poll_job(self._http, self._base, job["job_id"], ceiling=max(0.1, time_for_poll),
                                  poll_after_s=0, interactive=True)
        except BrokerJobPending:
            await self._cancel(job["job_id"])
            return QueueResult("timeout", spent(), error_kind="deadline")
        except asyncio.CancelledError:
            await self._cancel(job["job_id"])
            raise
        except BrokerJobGone:
            return QueueResult("error", spent(), error_kind="job_gone")
        except BrokerJobErrored as e:
            outcome, kind = classify_refusal(None, str(e))
            return QueueResult(outcome, spent(), error_kind=kind)
        except BrokerCallFailed as e:
            outcome, kind = classify_refusal(e.status, str(e))
            return QueueResult(outcome, spent(), error_kind=kind)
        except ValueError:
            return QueueResult("error", spent(), error_kind="bad_response")
        if not isinstance(data, dict):
            return QueueResult("error", spent(), error_kind="bad_response")
        return self._done(data, spent(), job["job_id"])

    @staticmethod
    def _done(data: dict[str, Any], ms: int, job_id: int | None = None) -> QueueResult:
        meta = data.get("result_meta")
        route = data.get("route")
        if (not isinstance(route, dict) or not route) and isinstance(meta, dict):
            route = meta.get("route")
        route = dict(route) if isinstance(route, dict) else {}
        chosen = route.get("chosen")
        chosen = dict(chosen) if isinstance(chosen, dict) else {}
        for key, limit in (("provider", 64), ("model", 128)):
            chosen[key] = _reported_label(chosen.get(key), limit) or _reported_label(data.get(key), limit)
        if chosen:
            route["chosen"] = chosen
        text = data.get("text") or data.get("result_text") or ""
        return QueueResult("ok", ms, text=text if isinstance(text, str) else "",
                           route=route, served_model=_reported_label(data.get("model_served"), 128),
                           usage={**usage_fields(data), **cache_fields(data),
                                  "provider": _reported_label(data.get("provider"), 50), "job_id": data.get("job_id") or job_id})


def _reported_label(value: object, limit: int) -> str | None:
    if isinstance(value, str) and (value := value.strip()) and value.isprintable():
        return value[:limit]
    return None


def _json_object(r: httpx.Response) -> dict[str, Any] | None:
    try:
        data = r.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None
