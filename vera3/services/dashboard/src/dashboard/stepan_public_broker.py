"""Isolated subscription-only AIbroker requests for the public Stepan demo."""
from __future__ import annotations

import asyncio
import os
import re

from httpx import AsyncClient, HTTPError
from vera_shared.llm import broker_conn
from vera_shared.llm.broker_errors import BrokerCallFailed
from vera_shared.llm.broker_jobs import poll_job


async def reply(messages: list[dict[str, str]]) -> str:
    """Return plain text or raise a generic error without exposing the conversation."""
    base = os.getenv("BROKER_URL", "").strip().rstrip("/")
    key = os.getenv("STEPAN_PUBLIC_BROKER_PROJECT_KEY", "").strip()
    model = os.getenv("STEPAN_PUBLIC_BROKER_MODEL", "").strip()
    private = {os.getenv("BROKER_PROJECT_KEY", "").strip(), broker_conn.BROKER_PROJECT_KEY.strip()}
    if (not base or not key or key in private
            or not re.fullmatch(r"codex-sub/[a-zA-Z0-9][a-zA-Z0-9_.-]*", model)):
        raise RuntimeError("Stepan broker unavailable")
    if (len(messages) < 2 or messages[0].get("role") != "system" or messages[-1].get("role") != "user"
            or any(set(m) != {"role", "content"} or not isinstance(m["content"], str)
                   or (i and m["role"] not in {"user", "assistant"}) for i, m in enumerate(messages))):
        raise RuntimeError("Invalid Stepan messages")

    # The shared chat client carries Vera's credentials and can fall back to another route.
    payload = {
        "messages": messages, "workflow": "stepan.public", "model": model,
        "key_tier": "subscription", "strict_provider": True, "no_shell": True,
    }
    try:
        async with asyncio.timeout(60), AsyncClient(
            headers={"X-Project-Key": key}, timeout=15, trust_env=False,
        ) as client:
            response = await client.post(f"{base}/v1/jobs", params={"capability": "chat:fast"}, json=payload)
            job_id = response.raise_for_status().json()["job_id"]
            if type(job_id) is not int or job_id <= 0:
                raise ValueError
            data = await poll_job(client, base, job_id, ceiling=55, poll_after_s=0, long_poll=True)
            text = data.get("text")
            if (data.get("job_id") == job_id and data.get("provider") == "codex-sub"
                    and data.get("model") == model and data.get("billing_type") == "subscription"
                    and data.get("key_tier") is None and data.get("cost_usd") in (None, 0)
                    and not data.get("tool_calls")
                    and isinstance(text, str) and text.strip()):
                return text.strip()
    except (HTTPError, BrokerCallFailed, TimeoutError, ValueError, TypeError, KeyError, AttributeError):
        # A broker error body can echo the prompt. Never propagate it to public logs.
        pass
    raise RuntimeError("Stepan broker unavailable")
