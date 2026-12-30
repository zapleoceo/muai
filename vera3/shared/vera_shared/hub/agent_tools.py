"""Signed internal requests. No upstream keys or caller-selected URLs.

A failed request gives a short reason code instead of an empty answer. The log gets the code,
the operation and the tool name only: no arguments, keys, signatures or response texts.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import re
import secrets
import time

import httpx
from httpx import ConnectError, ConnectTimeout, HTTPError, TimeoutException

from .secrets import HubKeyMissing, hub_key

PATH = "/internal/agent-tools"
SIGNATURE = "X-Hub-Agent-Signature"
SEARCH = frozenset({"tool:vera:search", "tool:vera:search-quick", "tool:vera:agent-loop"})
MAX_BYTES = 16384

NO_KEY = "no_key"            # no signing key of 32+ characters
TOO_LARGE = "too_large"      # request over MAX_BYTES or not JSON; nothing was sent
TIMEOUT = "timeout"          # Hub did not answer in time
UNREACHABLE = "unreachable"  # no connection to Hub
REFUSED = "refused"          # Hub answered 4xx, or refused the call itself
HUB_FAILED = "hub_failed"    # Hub answered 5xx
BAD_ANSWER = "bad_answer"    # any other status or an answer of an unexpected shape
REASONS = frozenset({NO_KEY, TOO_LARGE, TIMEOUT, UNREACHABLE, REFUSED, HUB_FAILED, BAD_ANSWER})

log = logging.getLogger(__name__)
_NAME = re.compile(r"[A-Za-z0-9_:.-]{1,96}")


class HubToolError(Exception):
    """Hub gave no usable answer. `reason` is one of REASONS, never a response text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def sign_agent_request(key: str, raw: bytes) -> str:
    return hmac.digest(key.encode(), b"hub-agent-tools-v1\0" + raw, "sha256").hex()


def _status_reason(status: int) -> str:
    if status == 413:
        return TOO_LARGE
    if 400 <= status < 500:
        return REFUSED
    if status >= 500:
        return HUB_FAILED
    return BAD_ANSWER


def _key(subject: str) -> str:
    key = os.getenv("HUB_SEARCH_KEY", "").strip() if subject in SEARCH else ""
    try:
        key = key or hub_key()
    except HubKeyMissing:
        raise HubToolError(NO_KEY) from None
    if len(key) < 32:
        raise HubToolError(NO_KEY)
    return key


async def _send(subject: str, op: str, params: dict) -> dict:
    key = _key(subject)
    try:
        data = {"subject": subject, "op": op, "at": int(time.time()),
                "nonce": secrets.token_hex(16), **params}
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        raise HubToolError(TOO_LARGE) from None
    if len(raw) > MAX_BYTES:
        raise HubToolError(TOO_LARGE)
    headers = {SIGNATURE: sign_agent_request(key, raw), "Content-Type": "application/json"}
    try:
        # Torrent metadata has a 35-second source deadline and a 40-second Hub deadline.
        timeout = 45 if op == "call" and params.get("name") == "vera__torrent__search_torrents" else 10
        async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            response = await client.post("http://mcp-hub:8000" + PATH, content=raw, headers=headers)
    except (ConnectError, ConnectTimeout):
        raise HubToolError(UNREACHABLE) from None
    except TimeoutException:
        raise HubToolError(TIMEOUT) from None
    except HTTPError:
        raise HubToolError(UNREACHABLE) from None
    if response.status_code != 200:
        raise HubToolError(_status_reason(response.status_code))
    try:
        body = response.json()
    except ValueError:
        raise HubToolError(BAD_ANSWER) from None
    if not isinstance(body, dict):
        raise HubToolError(BAD_ANSWER)
    return body


def _failed(op: str, tool: str, reason: str, subject: str) -> HubToolError:
    # Only names of a known form reach the log: a model-chosen string could forge log lines.
    tool = tool if _NAME.fullmatch(tool) else "-"
    subject = subject if _NAME.fullmatch(subject) else "-"
    log.warning("hub agent tool failed: op=%s tool=%s reason=%s subject=%s",
                op, tool, reason, subject)
    return HubToolError(reason)


async def _request(subject: str, op: str, **params) -> dict:
    """Hub answer or HubToolError. asyncio.CancelledError passes through."""
    tool = params["name"] if isinstance(params.get("name"), str) else ""
    try:
        return await _send(subject, op, params)
    except HubToolError as exc:
        raise _failed(op, tool, exc.reason, subject) from None
    except Exception as exc:  # the contract is a reason code; the type name is enough to debug
        log.warning("hub agent tool error type: %s", type(exc).__name__)
        raise _failed(op, tool, BAD_ANSWER, subject) from None


def _failure(reason: str) -> dict:
    return {"content": [{"type": "text", "text": f"Hub tool call failed: {reason}"}],
            "isError": True, "reason": reason}


async def list_tools(subject_id: str, *, strict: bool = False) -> list[dict]:
    """Granted tools. On failure `[]`, or HubToolError with `strict=True`."""
    try:
        tools = (await _request(subject_id, "list")).get("tools")
        if not isinstance(tools, list):
            raise _failed("list", "", BAD_ANSWER, subject_id)
    except HubToolError:
        if strict:
            raise
        return []
    return tools


async def call_tool(subject_id: str, name: str, arguments: dict) -> dict:
    """Tool result, or `isError` with a short `reason` code that the model and the agent see."""
    try:
        body = await _request(subject_id, "call", name=name, arguments=arguments)
    except HubToolError as exc:
        return _failure(exc.reason)
    if body.get("isError") is False and isinstance(body.get("content"), list):
        return body
    # Hub refuses with a bare isError: revoked grant, schema mismatch or an error of the tool.
    reason = REFUSED if body.get("isError") is True else BAD_ANSWER
    _failed("call", name, reason, subject_id)
    return _failure(reason)
