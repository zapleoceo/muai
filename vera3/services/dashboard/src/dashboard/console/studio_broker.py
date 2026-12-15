"""Project-scoped Broker requests for Studio. No admin or other project keys."""
from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import HTTPException
from vera_shared.office.ports.model_gateway import ModelInfo
from vera_shared.redact_view import redact_view

SOURCE = "vera-studio"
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


def fields(data: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: data[k] for k in keys if k in data}


async def request(path: str, *, post: dict[str, Any] | None = None,
                  key: str | None = None, **params: str) -> dict[str, Any]:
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
        raise HTTPException(code if code in (404, 409, 429) else 502,
                            ERRORS.get(code, f"Брокер отклонил запрос ({code})")) from exc
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Брокер не ответил или вернул неверные данные") from exc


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
        out.append({**fields(m, ("id", "name", "owned_by", "capabilities", "billing_type",
                                "available", "supports_tools")), "eligible": usable, "chat": cap})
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


async def usage() -> dict[str, Any]:
    data = await request("usage")
    if not isinstance(data.get("total"), dict) or not isinstance(data.get("limits"), dict):
        raise HTTPException(502, "Нет данных о расходах")
    metrics = ("cost_usd", "calls", "tokens_in", "tokens_out")
    return {
        **fields(data, ("from", "to")),
        "total": fields(data["total"], metrics),
        "limits": fields(data["limits"], ("daily_cap_usd", "monthly_cap_usd",
                                          "today_usd", "month_usd")),
        "by_day": [fields(d, ("day", *metrics)) for d in data.get("by_day", [])],
        "by_capability": [fields(d, ("capability", *metrics))
                          for d in data.get("by_capability", [])],
    }


async def resolve_model(model_id: str) -> dict[str, Any]:
    """Catalog lookup happens before the final checks: no network between them and the POST."""
    model = next((m for m in await models() if m["id"] == model_id and m["eligible"]), None)
    if not model:
        raise HTTPException(409, "Подписочная модель сейчас недоступна")
    return model


async def submit(agent: dict[str, Any], model: dict[str, Any], prompt: str, priority: str,
                 request_id: str) -> dict[str, Any]:
    messages = []
    if agent["persona"]:
        messages.append({"role": "system", "content": agent["persona"]})
    messages.append({"role": "user", "content": prompt})
    payload = {"model": model["id"], "messages": messages, "priority": priority,
               "workflow": SOURCE, "labels": {"source": SOURCE, "agent": agent["agent_def_id"],
                                              "version": str(agent["version"])}}
    if model.get("owned_by") == "codex-sub":
        payload["no_shell"] = True
    job = await request("jobs", post=payload, key=f"{SOURCE}:{request_id}",
                        capability=model["chat"])
    if not isinstance(job.get("job_id"), int):
        raise HTTPException(502, "Брокер не вернул номер запуска. Проверьте список")
    return fields(job, JOB_FIELDS)


def brief(job: dict[str, Any]) -> dict[str, Any]:
    labels = job.get("labels") or {}
    return {**fields(job, JOB_FIELDS), "agent": labels.get("agent"), "version": labels.get("version")}


async def jobs() -> dict[str, Any]:
    data = await request("jobs", **{"label.source": SOURCE, "limit": "40"})
    if not isinstance(data.get("jobs"), list) or any(
        not isinstance(j, dict) or not isinstance(j.get("labels") or {}, dict)
        or not isinstance(j.get("job_id"), int) for j in data["jobs"]
    ):
        raise HTTPException(502, "Нет данных о запусках Брокера")
    return {"jobs": [brief(j) for j in data["jobs"] if (j.get("labels") or {}).get("source") == SOURCE],
            "more": bool(data.get("next_cursor"))}


async def job_detail(job_id: int, *, cancel: bool = False) -> dict[str, Any]:
    row = await request(f"jobs/{job_id}")
    if (row.get("labels") or {}).get("source") != SOURCE or row.get("job_id") != job_id:
        raise HTTPException(404, "Запуск студии не найден")
    if cancel:
        return fields(await request(f"jobs/{job_id}/cancel", post={}), JOB_FIELDS)
    return {**brief(row), "text": redact_view(row["text"]) if row.get("text") else None}
