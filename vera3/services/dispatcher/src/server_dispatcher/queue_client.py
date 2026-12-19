"""Один вызов очереди Брокера `agent.server-dispatcher` на входящее (T1 §4.3, §5.2).

Три шага разных поставщиков проходит сам Брокер внутри очереди. Клиент отправляет
задание ровно один раз: ни повтора, ни отката на capability или другую очередь. Отказ по
политике или бюджету — окончательный ответ (сменой маршрута его не обходят). Текст отказа
и ответ поставщика в журнал не идут — только код исхода.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import httpx
from vera_shared.llm.broker_errors import (
    BrokerCallFailed,
    BrokerJobErrored,
    BrokerJobGone,
    BrokerJobPending,
)
from vera_shared.llm.broker_jobs import poll_job
from vera_shared.llm.queue_route import is_queue_absent

DEFAULT_QUEUE = "agent.server-dispatcher"
MAX_TOKENS = 400
OUTCOMES = ("ok", "timeout", "refused_policy", "refused_budget", "queue_absent", "error")
BUDGET_MARKS = ("budget cap", "request_cap_exhausted", "budget")


@dataclass(frozen=True)
class QueueResult:
    outcome: str
    ms: int
    text: str = ""
    error_kind: str | None = None
    route: dict[str, Any] = field(default_factory=dict)

    @property
    def refused(self) -> bool:
        return self.outcome in ("refused_policy", "refused_budget")


def classify_refusal(status: int | None, message: str) -> tuple[str, str]:
    """(исход, код ошибки) для отказа Брокера; сам текст дальше не передаётся."""
    lowered = message.lower()
    if status == 403:
        return "refused_policy", "policy"
    if any(mark in lowered for mark in BUDGET_MARKS):
        return "refused_budget", "budget"
    if is_queue_absent(status, message):
        return "queue_absent", "queue_absent"
    if "no step answered" in lowered:
        return "timeout", "queue_deadline"
    return "error", f"http_{status}" if status else "broker"


class QueueClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, project_key: str,
                 queue: str = DEFAULT_QUEUE) -> None:
        self._http = http
        self._base = base_url.rstrip("/")
        self._key = project_key
        self.queue = queue

    async def ask(self, messages: list[dict[str, str]], deadline_s: float, idem_key: str) -> QueueResult:
        started = time.monotonic()

        def spent() -> int:
            return int((time.monotonic() - started) * 1000)

        payload = {"messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0,
                   "workflow": "server-dispatcher", "priority": "interactive",
                   "response_format": {"type": "json_object"}}
        try:
            r = await self._http.post(
                f"{self._base}/v1/jobs", params={"queue": self.queue}, json=payload,
                headers={"X-Project-Key": self._key, "Idempotency-Key": idem_key},
                timeout=max(0.5, deadline_s))
        except httpx.TimeoutException:
            return QueueResult("timeout", spent(), error_kind="submit_timeout")
        except httpx.HTTPError as e:
            return QueueResult("error", spent(), error_kind=type(e).__name__)
        if r.status_code >= 400:
            outcome, kind = classify_refusal(r.status_code, r.text)
            return QueueResult(outcome, spent(), error_kind=kind)
        job = r.json()
        if job.get("status") == "done":
            return self._done(job, spent())
        try:
            data = await poll_job(self._http, self._base, job["job_id"],
                                  ceiling=max(0.1, deadline_s - spent() / 1000),
                                  poll_after_s=0, interactive=True)
        except BrokerJobPending:
            return QueueResult("timeout", spent(), error_kind="deadline")
        except BrokerJobGone:
            return QueueResult("error", spent(), error_kind="job_gone")
        except BrokerJobErrored as e:
            outcome, kind = classify_refusal(None, str(e))
            return QueueResult(outcome, spent(), error_kind=kind)
        except BrokerCallFailed as e:
            outcome, kind = classify_refusal(e.status, str(e))
            return QueueResult(outcome, spent(), error_kind=kind)
        return self._done(data, spent())

    @staticmethod
    def _done(data: dict[str, Any], ms: int) -> QueueResult:
        route = data.get("route") or (data.get("result_meta") or {}).get("route") or {}
        return QueueResult("ok", ms, text=data.get("text") or data.get("result_text") or "",
                           route=route if isinstance(route, dict) else {})
