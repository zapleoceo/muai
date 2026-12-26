"""Один POST в AIbroker и разбор его отказа в BrokerCallFailed."""
from __future__ import annotations

from typing import Any

import httpx

from vera_shared.llm import broker_conn
from vera_shared.llm.agent_registry import get_agent
from vera_shared.llm.broker_conn import BROKER_EMBED_TIMEOUT_S, _timeouts
from vera_shared.llm.broker_errors import (
    LOCAL_POOL,
    NETWORK,
    UNREACHABLE,
    BrokerCallFailed,
    _short,
)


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
        r = await c.post(f"{broker_conn.BROKER_URL}{path}", params=params, json=payload, headers=headers, **options)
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
