"""Signed internal requests. No upstream keys or caller-selected URLs."""
from __future__ import annotations

import hmac
import json
import os
import secrets
import time

import httpx

from .secrets import hub_key

PATH = "/internal/agent-tools"
SIGNATURE = "X-Hub-Agent-Signature"
SEARCH = frozenset({"tool:vera:search", "tool:vera:search-quick", "tool:vera:agent-loop"})
MAX_BYTES = 16384


def sign_agent_request(key: str, raw: bytes) -> str:
    return hmac.digest(key.encode(), b"hub-agent-tools-v1\0" + raw, "sha256").hex()


async def _request(subject: str, op: str, **params) -> dict:
    try:
        key = os.getenv("HUB_SEARCH_KEY", "").strip() if subject in SEARCH else ""
        key = key or hub_key()
        data = dict(subject=subject, op=op, at=int(time.time()), nonce=secrets.token_hex(16), **params)
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if len(key) < 32 or len(raw) > MAX_BYTES:
            return {}
        headers = {SIGNATURE: sign_agent_request(key, raw), "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False) as client:
            response = await client.post("http://mcp-hub:8000" + PATH, content=raw, headers=headers)
            if response.status_code == 200:
                body = response.json()
                if isinstance(body, dict):
                    return body
    except Exception:
        return {}
    return {}


async def list_tools(subject_id: str) -> list[dict]:
    tools = (await _request(subject_id, "list")).get("tools")
    return tools if isinstance(tools, list) else []


async def call_tool(subject_id: str, name: str, arguments: dict) -> dict:
    body = await _request(subject_id, "call", name=name, arguments=arguments)
    if body.get("isError") is False and isinstance(body.get("content"), list):
        return body
    return {"content": [], "isError": True}
