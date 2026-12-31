"""Project-scoped Broker requests for Studio. No admin or other project keys."""
from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from datetime import date
from typing import Annotated, Any, Literal

import httpx
from fastapi import HTTPException, Query
from vera_shared.llm.agent_registry import prepare_payload
from vera_shared.llm.runtime_activity import runtime_stamp
from vera_shared.llm.subscription_route import TIER, only_these
from vera_shared.office.ports.model_gateway import ModelInfo
from vera_shared.redact_view import redact_view

SOURCE = "vera-studio"
Hold = Callable[[dict[str, Any], dict[str, str]], Awaitable[None]]
CHAT = ("chat:fast", "chat:smart", "chat:code", "chat:deep", "chat:edit")
JOB_FIELDS = ("job_id", "status", "requested_model", "model_served", "created_at",
              "completed_at", "cancel_requested", "priority", "state")
ERRORS = {
    401: "Брокер отклонил ключ Веры",
    403: "У проекта Веры нет доступа к этой операции",
    404: "Запуск не найден",
    409: "Конфликт запуска. Обновите список",
    429: "Брокер исчерпал квоту. Повторите позже",
}


class BrokerError(HTTPException):
    """`status` is the Broker's own code, None without an answer. `existing_job_id` owns the repeated key."""

    def __init__(self, code: int, detail: str, *, status: int | None = None,
                 existing_job_id: int | None = None, kind: str | None = None) -> None:
        super().__init__(code, detail)
        self.status, self.existing_job_id, self.kind = status, existing_job_id, kind


def _existing_job(response: httpx.Response) -> int | None:
    try:
        ident = response.json()["detail"]["existing_job_id"]
    except (ValueError, KeyError, TypeError):
        return None
    return ident if type(ident) is int else None


def _kind(response: httpx.Response) -> str | None:
    """`error.type` of a refusal, at the top or inside `detail`."""
    try:
        body = response.json()
        kind = (body.get("error") or body["detail"]["error"])["type"]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return kind if isinstance(kind, str) else None


def fields(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: data[k] for k in keys if k in data}


async def request(path: str, *, post: dict[str, Any] | None = None,
                  key: str | None = None, **params: str | list[str]) -> dict[str, Any]:
    base = os.getenv("BROKER_URL", "").rstrip("/")
    token = os.getenv("BROKER_PROJECT_KEY", "")
    if not base or not token:
        raise HTTPException(503, "В дашборде Веры не настроено подключение к Брокеру")
    headers = {"X-Project-Key": token}
    if key:
        headers["Idempotency-Key"] = key
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=3),
                                     follow_redirects=False) as client:
            response = await client.request("GET" if post is None else "POST",
                                            f"{base}/v1/{path}", params=params,
                                            headers=headers, json=post)
            response.raise_for_status()
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError("invalid data")
            return data
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        raise BrokerError(code if code in (404, 409, 429) else 502,
                          ERRORS.get(code, f"Брокер отклонил запрос ({code})"), status=code,
                          existing_job_id=_existing_job(exc.response) if code == 409 else None,
                          kind=_kind(exc.response)) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise BrokerError(502, "Брокер не ответил или вернул неверные данные") from exc


async def models() -> list[dict[str, Any]]:
    rows = (await request("models")).get("data")
    if not isinstance(rows, list):
        raise HTTPException(502, "Брокер не вернул каталог")
    out = []
    for m in rows:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str):
            continue
        caps = m.get("capabilities")
        cap = next((c for c in CHAT if isinstance(caps, list) and c in caps), None)
        usable = (m.get("billing_type") == "subscription" and m.get("available") is True
                  and cap is not None and len(m["id"]) <= 64)
        # `offered: false` (the account does not list the model now) only leaves it out of new choices.
        # `eligible` ignores it: saved agents keep running.
        price = m.get("price")
        out.append({**fields(m, ("id", "name", "owned_by", "capabilities", "billing_type",
                                "available", "offered", "supports_tools", "modalities", "output_modalities",
                                "intelligence_index", "also_served_by", "video_queue_eligible", "video_queue_active")),
                    "price": fields(price, ("kind", "input_usd_per_mtok", "output_usd_per_mtok",
                                            "usd_per_minute", "usd_per_kchar")) if isinstance(price, dict) else {},
                    "eligible": usable, "chat": cap})
    return out


async def catalog() -> tuple[ModelInfo, ...]:
    return tuple(ModelInfo(m["id"], True, ("interactive", "batch"))
                 for m in await models() if m["eligible"])


async def pool() -> dict[str, int]:
    rows = (await request("health")).get("providers", [])
    metrics = ("alive", "cooldown", "dead", "total")
    if not isinstance(rows, list) or not rows or any(
        not isinstance(row, dict) or any(type(row.get(k)) is not int or row[k] < 0 for k in metrics)
        for row in rows
    ):
        raise HTTPException(502, "Нет данных о состоянии ключей")
    return {key: sum(row[key] for row in rows) for key in metrics}


async def usage(*, start: date | None = None, end: date | None = None,
                workflows: bool = False) -> dict[str, Any]:
    # Broker uses a half-open UTC range. Its default is month-to-date.
    params = {}
    if start or end:
        if not start or not end or not 1 <= (end - start).days <= 366:
            raise HTTPException(422, "Выберите период от 1 до 366 дней")
        params = {"from": start.isoformat(), "to": end.isoformat()}
    data = await request("usage", **params)
    if not isinstance(data.get("total"), dict) or not isinstance(data.get("limits"), dict):
        raise HTTPException(502, "Нет данных о расходах")
    metrics = ("cost_usd", "calls", "tokens_in", "tokens_out", "cache_read_tokens", "cache_hit_ratio")

    def breakdown(key: str) -> list[dict[str, Any]]:
        rows = data.get("by_" + key, [])
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise HTTPException(502, "Брокер вернул неверную разбивку расходов")
        return [fields(row, (key, *metrics)) for row in rows]

    result = {
        **fields(data, ("from", "to")),
        "total": fields(data["total"], metrics),
        "limits": fields(data["limits"], ("daily_cap_usd", "monthly_cap_usd",
                                          "today_usd", "month_usd")),
        "by_day": breakdown("day"),
        "by_capability": breakdown("capability"),
    }
    if workflows:
        rows = breakdown("workflow")
        for row in rows:
            name = row.get("workflow")
            row["workflow"] = redact_view(name) if isinstance(name, str) else None
        result["by_workflow"] = rows
    return result


async def console_usage(start: date | None = None, end: date | None = None) -> dict[str, Any]:
    """Keep user-defined workflow names out of agent tools and scheduled sources."""
    return await usage(start=start, end=end, workflows=True)


async def queue_ready(queue: str, *, subscription: bool = True, models: tuple[str, ...] = ()) -> bool:
    """The queue is configured, by default with a subscription step and the ban on paid keys.

    With `models` one of these subscription models has to be in the queue.
    A Broker that does not know the condition ignores the parameter and does not confirm it: the queue is not ready.
    It says nothing about who will answer."""
    if models:
        reply = await request(f"queues/{queue}/readiness", **only_these(models))
        return reply.get("ready") is True and reply.get("key_tier") == TIER
    if not subscription:
        return (await request(f"queues/{queue}/readiness")).get("ready") is True
    reply = await request(f"queues/{queue}/readiness", require_subscription="true", no_paid="true")
    return reply.get("ready") is True and reply.get("no_paid") is True


async def registered(job: dict[str, Any]) -> dict[str, Any]:
    """The reply with the model and the provider only as the Broker catalogue names them."""
    served, provider = job.get("model_served"), job.get("provider")
    try:
        rows = await models()
    except HTTPException:
        rows = []
    return {**job, "model_served": served if any(m["id"] == served for m in rows) else None,
            "provider": provider if any(m.get("owned_by") == provider for m in rows) else None}


async def resolve_model(model_id: str) -> dict[str, Any]:
    """Catalog lookup happens before the final checks: no network between them and the POST."""
    model = next((m for m in await models() if m["id"] == model_id and m["eligible"]), None)
    if not model:
        raise HTTPException(409, "Подписочная модель сейчас недоступна")
    return model


async def submit(agent: dict[str, Any], model: dict[str, Any], prompt: str, priority: str,
                 request_id: str, before_post: Hold | None = None) -> dict[str, Any]:
    """`before_post` receives the exact body and query right before the POST."""
    messages = []
    if agent["persona"]:
        messages.append({"role": "system", "content": agent["persona"]})
    messages.append({"role": "user", "content": prompt})
    payload = {"model": model["id"], "messages": messages, "priority": priority,
               "workflow": SOURCE, "labels": {"source": SOURCE, "agent": agent["agent_def_id"],
                                              "version": str(agent["version"])}}
    if model.get("owned_by") == "codex-sub" or agent.get("connector_read") or agent.get("no_shell"):
        payload["no_shell"] = True
    payload = await prepare_payload("studio", payload)
    if agent["agent_def_id"] == "staff-torrent-search":
        payload.update(only_these((model["id"],)))
    target = {"capability": model["chat"]}
    if before_post:
        payload["trace_id"] = request_id
        await before_post(payload, target)
    return await post_job(payload, request_id, target)


async def post_job(payload: dict[str, Any], ticket: str, target: dict[str, str]) -> dict[str, Any]:
    """The same ticket with the same payload returns the same job."""
    job = await request("jobs", post=payload, key=f"{SOURCE}:{ticket}", **target)
    if not isinstance(job.get("job_id"), int):
        raise HTTPException(502, "Брокер не вернул номер запуска. Проверьте список")
    return fields(job, JOB_FIELDS)


def brief(job: dict[str, Any]) -> dict[str, Any]:
    labels = job.get("labels") or {}
    return {**fields(job, JOB_FIELDS), "agent": labels.get("agent"), "version": labels.get("version")}


async def jobs(status: Literal["pending", "running", "done", "error", "cancelled"] | None = None,
               cursor: Annotated[str | None, Query(pattern=r"^[A-Za-z0-9_-]{1,256}$")] = None) -> dict[str, Any]:
    params = {"label.source": SOURCE, "limit": "40"}
    if status:
        params["status"] = status
    if cursor:
        params["cursor"] = cursor
    data = await request("jobs", **params)
    if not isinstance(data.get("jobs"), list) or any(
        not isinstance(j, dict) or not isinstance(j.get("labels") or {}, dict)
        or not isinstance(j.get("job_id"), int) for j in data["jobs"]
    ):
        raise HTTPException(502, "Нет данных о запусках Брокера")
    rows = [{**brief(j), **fields(j, ("started_at", "capability", "model", "retry_count"))}
            for j in data["jobs"] if (j.get("labels") or {}).get("source") == SOURCE]
    return {"jobs": rows, "more": bool(data.get("next_cursor")), "next_cursor": data.get("next_cursor")}


async def job(job_id: int) -> dict[str, Any]:
    """The whole Broker reply about a job of the dashboard."""
    row = await request(f"jobs/{job_id}")
    if (row.get("labels") or {}).get("source") != SOURCE or row.get("job_id") != job_id:
        raise BrokerError(404, "Запуск студии не найден", status=404)
    return row


async def job_detail(job_id: int, *, cancel: bool = False) -> dict[str, Any]:
    row = await job(job_id)
    if cancel:
        return fields(await request(f"jobs/{job_id}/cancel", post={}), JOB_FIELDS)
    runtime = runtime_stamp(row.get("labels"))
    return {**brief(row), **({"runtime": runtime} if runtime else {}),
            **fields(row, ("provider", "model", "model_served", "tokens_in", "tokens_out", "latency_ms", "run_ms",
                                        "cache_read_tokens", "cache_write_tokens", "cache_in_input", "reasoning_tokens",
                                        "billing_type", "key_tier", "billed_usd", "cost_usd", "error_code")),
            "text": redact_view(row["text"]) if row.get("text") else None}
